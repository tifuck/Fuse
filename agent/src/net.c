/* Fuse connector: TLS + WebSocket transport (URL parse, connect, framing). */
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <sys/socket.h>
#include <sys/types.h>

#include <openssl/err.h>
#include <openssl/evp.h>
#include <openssl/rand.h>
#include <openssl/ssl.h>

#include "agent.h"
#include "jobs.h"
#include "lifecycle.h"
#include "net.h"
#include "reconnect.h"

int parse_url(const char *raw, struct url *u) {
    memset(u, 0, sizeof(*u));
    if (strncmp(raw, "https://", 8) != 0) return -1;
    const char *p = raw + 8;
    const char *slash = strchr(p, '/');
    size_t hostlen;
    u->port = 443;
    if (*p == '[') {
        /* IPv6 literal: host ends at ']'; a colon must follow it. */
        const char *close = strchr(p, ']');
        if (!close) return -1;
        hostlen = (size_t)(close - (p + 1));
        if (hostlen == 0 || hostlen >= sizeof(u->host)) return -1;
        memcpy(u->host, p + 1, hostlen);
        u->host[hostlen] = 0;
        if (close[1] == ':') {
            u->port = atoi(close + 2);
            if (u->port <= 0 || u->port > 65535) return -1;
        } else if (close[1] && close[1] != '/') {
            return -1;
        }
        slash = strchr(close, '/');
    } else {
        const char *colon = strchr(p, ':');
        if (colon && (!slash || colon < slash)) {
            hostlen = (size_t)(colon - p);
            u->port = atoi(colon + 1);
            if (u->port <= 0 || u->port > 65535) return -1;
        } else {
            hostlen = slash ? (size_t)(slash - p) : strlen(p);
        }
        if (hostlen == 0 || hostlen >= sizeof(u->host)) return -1;
        memcpy(u->host, p, hostlen);
        u->host[hostlen] = 0;
    }
    if (slash) {
        if (strlen(slash) >= sizeof(u->path)) return -1;
        strncpy(u->path, slash, sizeof(u->path) - 1);
    } else {
        strcpy(u->path, "/");
    }
    return 0;
}

/* Host header value: IPv6 literals bracketed, non-default port kept. */
void url_host_header(const struct url *u, char *out, size_t cap) {
    const char *fmt = strchr(u->host, ':') ? "[%s]" : "%s";
    int n = snprintf(out, cap, fmt, u->host);
    if (u->port != 443 && n > 0 && (size_t)n < cap) snprintf(out + n, cap - (size_t)n, ":%d", u->port);
}

/* base path (no trailing slash) + suffix: Fuse may be served under a prefix. */
int url_join_path(struct url *u, const char *suffix) {
    size_t n = strlen(u->path);
    while (n && u->path[n - 1] == '/') n--;
    if (n + strlen(suffix) >= sizeof(u->path)) return -1;
    strcpy(u->path + n, suffix);
    return 0;
}

static int set_nonblock(int fd, int on) {
    int fl = fcntl(fd, F_GETFL, 0);
    if (fl < 0) return -1;
    if (on) fl |= O_NONBLOCK;
    else fl &= ~O_NONBLOCK;
    return fcntl(fd, F_SETFL, fl);
}

static void tune_sock(int fd) {
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof(one));
#ifdef TCP_KEEPIDLE
    {
        int idle = 30, intvl = 10, cnt = 3;
        setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &idle, sizeof(idle));
        setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &intvl, sizeof(intvl));
        setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &cnt, sizeof(cnt));
    }
#endif
#ifdef TCP_USER_TIMEOUT
    {
        int uto = 20000;
        setsockopt(fd, IPPROTO_TCP, TCP_USER_TIMEOUT, &uto, sizeof(uto));
    }
#endif
#ifdef TCP_NODELAY
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
#endif
}

static int wait_fd(int fd, int events, int timeout_ms) {
    int64_t deadline = now_mono_ms() + (timeout_ms < 0 ? 0 : timeout_ms);
    for (;;) {
        int left = timeout_ms;
        if (timeout_ms >= 0) {
            left = (int)(deadline - now_mono_ms());
            if (left <= 0) return 0;
        }
        struct pollfd p[3];
        int n = 1;
        int wake_i = -1, stop_i = -1;
        p[0].fd = fd;
        p[0].events = (short)events;
        p[0].revents = 0;
        if (g_wake_rd >= 0) {
            wake_i = n;
            p[n].fd = g_wake_rd;
            p[n].events = POLLIN;
            p[n].revents = 0;
            n++;
        }
        if (g_main_stop_rd >= 0) {
            stop_i = n;
            p[n].fd = g_main_stop_rd;
            p[n].events = POLLIN;
            p[n].revents = 0;
            n++;
        }
        int pr = poll(p, n, left);
        if (wake_i >= 0 && (p[wake_i].revents & POLLIN)) consume_wake();
        if (stop_i >= 0 && (p[stop_i].revents & POLLIN)) record_main_stop();
        if (pr < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (g_wake_reason || g_stop_main) return -2;
        if (pr == 0) return 0;
        if (p[0].revents & (POLLERR | POLLHUP | POLLNVAL)) {
            if (p[0].revents & events) return 1;
            return -1;
        }
        if (p[0].revents & events) return 1;
    }
}

static int stop_seen(void) { return __atomic_load_n(&g_stop_main, __ATOMIC_RELAXED); }

/* Background-thread wait (the self-update fetch): the socket alone. The
 * wake and stop pipes have one reader, the session loop: polling them here
 * stole its wake bytes. A stop is seen through g_stop_main instead, read
 * every 250 ms. */
static int wait_sock(int fd, int events, int timeout_ms) {
    int64_t deadline = now_mono_ms() + timeout_ms;
    for (;;) {
        if (stop_seen()) return -2;
        int64_t left = deadline - now_mono_ms();
        if (left <= 0) return 0;
        struct pollfd p = {fd, (short)events, 0};
        int pr = poll(&p, 1, left < 250 ? (int)left : 250);
        if (pr < 0 && errno != EINTR) return -1;
        if (pr > 0) return (p.revents & events) ? 1 : -1;
    }
}

static int wait_io(int fd, int events, int timeout_ms, int bg) {
    return bg ? wait_sock(fd, events, timeout_ms) : wait_fd(fd, events, timeout_ms);
}

static int wait_ssl(struct tls *t, int ssl_err, int timeout_ms) {
    int events = (ssl_err == SSL_ERROR_WANT_WRITE) ? POLLOUT : POLLIN;
    return wait_io(t->fd, events, timeout_ms, t->bg);
}

/* Keep resolver preference within a family, but try the other family next
 * even if the first several addresses are all on a blackholed route. */
static const struct addrinfo *next_family(const struct addrinfo *a, int family) {
    while (a && a->ai_family != family) a = a->ai_next;
    return a;
}

/* Only a stagger timeout can increase the number in flight: a failure
 * frees its slot and advances the next launch immediately. */
int tcp_race(const struct addrinfo *res, int bg, int64_t deadline) {
    enum { MAX_DIALS = 1 + CONNECT_TIMEOUT_MS / CONNECT_STAGGER_MS };
    struct pollfd p[MAX_DIALS + 2];
    const struct addrinfo *next[2] = {next_family(res, AF_INET), next_family(res, AF_INET6)};
    int family = res && res->ai_family == AF_INET6;
    int n = 0, winner = -1;
    int64_t launch = 0;
    while (!stop_seen() && (bg || !g_wake_reason)) {
        int64_t now = now_mono_ms();
        if (now >= deadline) break;
        if (!next[family]) family ^= 1;
        const struct addrinfo *a = next[family];
        if (a && n < MAX_DIALS && now >= launch) {
            next[family] = next_family(a->ai_next, a->ai_family);
            family ^= 1;
            int fd = socket(a->ai_family, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, a->ai_protocol);
            if (fd < 0) continue;
            tune_sock(fd);
            if (connect(fd, a->ai_addr, a->ai_addrlen) == 0) {
                winner = fd;
                break;
            }
            if (errno != EINPROGRESS) {
                close(fd);
                continue;
            }
            p[n++] = (struct pollfd){fd, POLLOUT, 0};
            launch = now + CONNECT_STAGGER_MS;
            continue;
        }
        if (!n) break;
        int64_t until = a && n < MAX_DIALS && launch < deadline ? launch : deadline;
        int wait = (int)(until - now);
        if (bg && wait > 250) wait = 250;
        p[n] = (struct pollfd){bg ? -1 : g_wake_rd, POLLIN, 0};
        p[n + 1] = (struct pollfd){bg ? -1 : g_main_stop_rd, POLLIN, 0};
        if (poll(p, n + 2, wait) < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (p[n].revents & POLLIN) consume_wake();
        if (p[n + 1].revents & POLLIN) record_main_stop();
        if (stop_seen() || (!bg && g_wake_reason) || now_mono_ms() >= deadline) break;
        for (int i = 0; i < n;) {
            if (!p[i].revents) {
                i++;
                continue;
            }
            int err = 0;
            socklen_t len = sizeof(err);
            if ((p[i].revents & POLLOUT) && getsockopt(p[i].fd, SOL_SOCKET, SO_ERROR, &err, &len) == 0 && !err) {
                winner = p[i].fd;
                break;
            }
            close(p[i].fd);
            p[i] = p[--n];
            launch = 0;
        }
        if (winner >= 0) break;
    }
    for (int i = 0; i < n; i++)
        if (p[i].fd != winner) close(p[i].fd);
    return winner;
}

/* One client context per process: building it parsed the CA bundle
 * (~12 ms) on every reconnect. Thread-safe once set up. */
static SSL_CTX *s_ctx;
static pthread_once_t s_ctx_once = PTHREAD_ONCE_INIT;

/* The system CA bundle by fixed path, never OpenSSL's default paths: the
 * static arm64 build's OPENSSLDIR is under /tmp, so any local user could
 * plant a trusted cert there (and a clean host has no CAs there at all). */
static const char *const CA_FILES[] = {
    "/etc/ssl/certs/ca-certificates.crt",                /* Debian, Ubuntu, Arch, Alpine */
    "/etc/pki/tls/certs/ca-bundle.crt",                  /* Fedora, RHEL */
    "/etc/ssl/ca-bundle.pem",                            /* openSUSE */
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem", /* RHEL, CentOS */
    "/etc/ssl/cert.pem",                                 /* Alpine, others */
    NULL,
};

/* SSL_CERT_FILE first, then the first file in files that yields a cert.
 * Returns the loaded path, or NULL when nothing loaded. */
const char *tls_load_ca(SSL_CTX *ctx, const char *const *files) {
    const char *env = getenv("SSL_CERT_FILE");
    if (env && *env && SSL_CTX_load_verify_locations(ctx, env, NULL) == 1) return env;
    for (; *files; files++)
        if (SSL_CTX_load_verify_locations(ctx, *files, NULL) == 1) return *files;
    return NULL;
}

static void ctx_init(void) {
    s_ctx = SSL_CTX_new(TLS_client_method());
    if (!s_ctx) return;
    SSL_CTX_set_verify(s_ctx, SSL_VERIFY_PEER, NULL);
    SSL_CTX_set_min_proto_version(s_ctx, TLS1_2_VERSION);
    if (!tls_load_ca(s_ctx, CA_FILES)) {
        fprintf(stderr, "fuse-agent: no CA bundle found (set SSL_CERT_FILE or install ca-certificates); "
                        "refusing TLS connections\n");
        SSL_CTX_free(s_ctx);
        s_ctx = NULL;
    }
}

/* The last resumable session, keyed by host:port, so a reconnect resumes
 * instead of repeating the full handshake and certificate check. */
static pthread_mutex_t s_sess_mu = PTHREAD_MUTEX_INITIALIZER;
static SSL_SESSION *s_sess;
static char s_sess_key[sizeof(((struct tls *)0)->sess_key)];

/* The http op's sessions, also under s_sess_mu: a search or page fetch to
 * the same host, address and port resumes instead of repeating the full
 * handshake. Only sessions the server offered: its hello offers no ticket,
 * so a TLS 1.3 ticket or a TLS 1.2 session id. The oldest entry goes first. */
#define HTTP_SESS_MAX 8
static struct {
    char key[sizeof(((struct tls *)0)->sess_key)];
    SSL_SESSION *sess;
} s_http_sess[HTTP_SESS_MAX];
static int s_http_next;

static int http_sess_find(const char *key) {
    for (int i = 0; i < HTTP_SESS_MAX; i++)
        if (s_http_sess[i].sess && strcmp(s_http_sess[i].key, key) == 0) return i;
    return -1;
}

static int tls_open(struct tls *t, const struct url *u, int bg) {
    memset(t, 0, sizeof(*t));
    t->fd = -1;
    t->bg = bg;
    pthread_once(&s_ctx_once, ctx_init);
    if (!s_ctx) return -1;
    snprintf(t->sess_key, sizeof(t->sess_key), "%s:%d", u->host, u->port);
    struct addrinfo hints, *res = NULL;
    char port[8];
    snprintf(port, sizeof(port), "%d", u->port);
    memset(&hints, 0, sizeof(hints));
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_family = AF_UNSPEC;
    if (getaddrinfo(u->host, port, &hints, &res) != 0) return -1;
    int fd = tcp_race(res, bg, now_mono_ms() + CONNECT_TIMEOUT_MS);
    freeaddrinfo(res);
    if (fd < 0) return -1;
    SSL *ssl = SSL_new(s_ctx);
    /* SSL_set1_host failing would leave the peer's hostname unchecked:
     * refuse the connection rather than accept any trusted certificate. */
    if (!ssl || SSL_set_fd(ssl, fd) != 1 || SSL_set_tlsext_host_name(ssl, u->host) != 1 ||
        SSL_set1_host(ssl, u->host) != 1) {
        if (ssl) SSL_free(ssl);
        close(fd);
        return -1;
    }
    pthread_mutex_lock(&s_sess_mu);
    if (s_sess && strcmp(s_sess_key, t->sess_key) == 0) SSL_set_session(ssl, s_sess);
    pthread_mutex_unlock(&s_sess_mu);
    int64_t deadline = now_mono_ms() + CONNECT_TIMEOUT_MS;
    for (;;) {
        int rc = SSL_connect(ssl);
        if (rc == 1) break;
        int err = SSL_get_error(ssl, rc);
        if (err != SSL_ERROR_WANT_READ && err != SSL_ERROR_WANT_WRITE) {
            SSL_free(ssl);
            close(fd);
            return -1;
        }
        int64_t left = deadline - now_mono_ms();
        int events = (err == SSL_ERROR_WANT_WRITE) ? POLLOUT : POLLIN;
        if (left <= 0 || wait_io(fd, events, (int)left, bg) <= 0) {
            SSL_free(ssl);
            close(fd);
            return -1;
        }
    }
    t->fd = fd;
    t->ssl = ssl;
    return 0;
}

int tls_connect(struct tls *t, const struct url *u) { return tls_open(t, u, 0); }

int tls_connect_bg(struct tls *t, const struct url *u) { return tls_open(t, u, 1); }

/* Worker-thread wait for the http op: the socket alone, never the wake or
 * stop pipes. Their single reader is the session loop, and a reconnect wake
 * must not end a fetch. The cancel flag is polled every 250 ms. */
static int wait_job(int fd, int events, int64_t deadline, struct job *job) {
    for (;;) {
        if (job_cancelled(job)) return TLS_CANCELLED;
        int64_t left = deadline - now_mono_ms();
        if (left <= 0) return TLS_TIMEOUT;
        struct pollfd p = {fd, (short)events, 0};
        int pr = poll(&p, 1, left < 250 ? (int)left : 250);
        if (pr < 0 && errno != EINTR) return TLS_FAIL;
        if (pr > 0) return 1; /* an error or hangup is reported by the I/O call */
    }
}

/* Plain socket I/O for the SOCKS5 exchange, before TLS starts. */
static int sock_write_job(int fd, const unsigned char *p, size_t n, int64_t deadline, struct job *job) {
    while (n) {
        ssize_t k = send(fd, p, n, MSG_NOSIGNAL);
        if (k > 0) {
            p += k;
            n -= (size_t)k;
            continue;
        }
        if (k < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) return TLS_PROXY;
        int w = wait_job(fd, POLLOUT, deadline, job);
        if (w < 0) return w;
    }
    return 0;
}

static int sock_read_job(int fd, unsigned char *p, size_t n, int64_t deadline, struct job *job) {
    while (n) {
        ssize_t k = recv(fd, p, n, 0);
        if (k > 0) {
            p += k;
            n -= (size_t)k;
            continue;
        }
        if (k == 0 || (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) return TLS_PROXY;
        int w = wait_job(fd, POLLIN, deadline, job);
        if (w < 0) return w;
    }
    return 0;
}

static int socks_connect(int fd, const struct sockaddr *sa, const struct socks *px, int64_t deadline,
                         struct job *job) {
    size_t ulen = px->user ? strlen(px->user) : 0, plen = px->pass ? strlen(px->pass) : 0;
    if (ulen > 255 || plen > 255) return TLS_PROXY;
    unsigned char b[3 + 255 + 255];
    unsigned char method = ulen ? 2 : 0;
    int rc;
    b[0] = 5, b[1] = 1, b[2] = method;
    if ((rc = sock_write_job(fd, b, 3, deadline, job)) != 0 || (rc = sock_read_job(fd, b, 2, deadline, job)) != 0)
        return rc;
    if (b[0] != 5 || b[1] != method) return TLS_PROXY;
    if (method == 2) {
        size_t n = 0;
        b[n++] = 1;
        b[n++] = (unsigned char)ulen;
        memcpy(b + n, px->user, ulen);
        n += ulen;
        b[n++] = (unsigned char)plen;
        memcpy(b + n, px->pass, plen);
        n += plen;
        rc = sock_write_job(fd, b, n, deadline, job);
        OPENSSL_cleanse(b, n);
        if (rc != 0 || (rc = sock_read_job(fd, b, 2, deadline, job)) != 0) return rc;
        if (b[1] != 0) return TLS_PROXY;
    }
    size_t n = 0;
    b[n++] = 5, b[n++] = 1, b[n++] = 0;
    if (sa->sa_family == AF_INET) {
        const struct sockaddr_in *v4 = (const struct sockaddr_in *)sa;
        b[n++] = 1;
        memcpy(b + n, &v4->sin_addr, 4);
        n += 4;
        memcpy(b + n, &v4->sin_port, 2);
    } else {
        const struct sockaddr_in6 *v6 = (const struct sockaddr_in6 *)sa;
        b[n++] = 4;
        memcpy(b + n, &v6->sin6_addr, 16);
        n += 16;
        memcpy(b + n, &v6->sin6_port, 2);
    }
    n += 2;
    if ((rc = sock_write_job(fd, b, n, deadline, job)) != 0 || (rc = sock_read_job(fd, b, 4, deadline, job)) != 0)
        return rc;
    if (b[0] != 5 || b[1] != 0) return TLS_PROXY;
    /* The bound address that follows is of no use here: read past it. */
    size_t skip = b[3] == 1 ? 6 : b[3] == 4 ? 18 : 0;
    if (b[3] == 3) {
        if ((rc = sock_read_job(fd, b, 1, deadline, job)) != 0) return rc;
        skip = (size_t)b[0] + 2;
    }
    if (!skip) return TLS_PROXY;
    return sock_read_job(fd, b, skip, deadline, job);
}

int tls_connect_ip(struct tls *t, const char *host, const struct sockaddr *sa, socklen_t len,
                   const struct socks *proxy, int64_t deadline, struct job *job) {
    memset(t, 0, sizeof(*t));
    t->fd = -1;
    t->pinned = 1;
    /* The verified name is part of the key: a session never skips the
     * hostname check for another host at the same address. */
    char ip[INET6_ADDRSTRLEN], port[8];
    if (getnameinfo(sa, len, ip, sizeof(ip), port, sizeof(port), NI_NUMERICHOST | NI_NUMERICSERV) == 0) {
        int kn = snprintf(t->sess_key, sizeof(t->sess_key), "%s %s %s", host, ip, port);
        if (kn < 0 || (size_t)kn >= sizeof(t->sess_key)) t->sess_key[0] = 0;
    }
    pthread_once(&s_ctx_once, ctx_init);
    if (!s_ctx) return TLS_HANDSHAKE;
    const struct sockaddr *to = proxy ? proxy->sa : sa;
    int fd = socket(to->sa_family, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return TLS_FAIL;
    set_nonblock(fd, 1);
    tune_sock(fd);
    int rc = 0;
    if (connect(fd, to, proxy ? proxy->len : len) != 0) {
        int err = 0;
        socklen_t elen = sizeof(err);
        if (errno != EINPROGRESS) rc = TLS_FAIL;
        else if ((rc = wait_job(fd, POLLOUT, deadline, job)) == 1)
            rc = (getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &elen) != 0 || err != 0) ? TLS_FAIL : 0;
    }
    if (proxy && rc == TLS_FAIL) rc = TLS_PROXY;
    if (proxy && rc == 0) rc = socks_connect(fd, sa, proxy, deadline, job);
    if (rc != 0) {
        close(fd);
        return rc;
    }
    SSL *ssl = SSL_new(s_ctx);
    /* As tls_connect: an unchecked hostname is refused, never accepted.
     * The hello offers ALPN http/1.1 and no session ticket, as a browser's
     * does: Yahoo search answers OpenSSL's default hello with HTTP 500. */
    static const unsigned char alpn[] = "\x08http/1.1";
    if (!ssl || SSL_set_fd(ssl, fd) != 1 || SSL_set_tlsext_host_name(ssl, host) != 1 ||
        SSL_set1_host(ssl, host) != 1 || SSL_set_alpn_protos(ssl, alpn, sizeof(alpn) - 1) != 0)
        rc = TLS_HANDSHAKE;
    if (ssl) SSL_set_options(ssl, SSL_OP_NO_TICKET);
#ifdef SSL_OP_IGNORE_UNEXPECTED_EOF
    /* Many servers close without close_notify; the Fuse server checks the
     * response length itself, so that is an end of stream, not an error. */
    if (ssl) SSL_set_options(ssl, SSL_OP_IGNORE_UNEXPECTED_EOF);
#endif
    if (rc == 0 && t->sess_key[0]) {
        pthread_mutex_lock(&s_sess_mu);
        int i = http_sess_find(t->sess_key);
        if (i >= 0) SSL_set_session(ssl, s_http_sess[i].sess);
        pthread_mutex_unlock(&s_sess_mu);
    }
    while (rc == 0) {
        int k = SSL_connect(ssl);
        if (k == 1) break;
        int err = SSL_get_error(ssl, k);
        if (err != SSL_ERROR_WANT_READ && err != SSL_ERROR_WANT_WRITE) rc = TLS_HANDSHAKE;
        else if ((rc = wait_job(fd, err == SSL_ERROR_WANT_WRITE ? POLLOUT : POLLIN, deadline, job)) == 1) rc = 0;
    }
    if (rc != 0) {
        if (ssl) SSL_free(ssl);
        close(fd);
        return rc;
    }
    t->fd = fd;
    t->ssl = ssl;
    return 0;
}

int tls_write_job(struct tls *t, const void *buf, size_t n, int64_t deadline, struct job *job) {
    const unsigned char *p = buf;
    while (n) {
        int k = SSL_write(t->ssl, p, (int)n);
        if (k > 0) {
            p += k;
            n -= (size_t)k;
            continue;
        }
        int err = SSL_get_error(t->ssl, k);
        if (err != SSL_ERROR_WANT_READ && err != SSL_ERROR_WANT_WRITE) return TLS_FAIL;
        int w = wait_job(t->fd, err == SSL_ERROR_WANT_WRITE ? POLLOUT : POLLIN, deadline, job);
        if (w < 0) return w;
    }
    return 0;
}

int tls_read_job(struct tls *t, void *buf, size_t n, int64_t deadline, struct job *job) {
    for (;;) {
        /* Checked per read too: a peer that never pauses would otherwise
         * never reach the wait below. */
        if (job_cancelled(job)) return TLS_CANCELLED;
        if (now_mono_ms() >= deadline) return TLS_TIMEOUT;
        errno = 0;
        int k = SSL_read(t->ssl, buf, (int)n);
        if (k > 0) return k;
        int err = SSL_get_error(t->ssl, k);
        /* OpenSSL 1.1.1 reports a close without close_notify as a syscall
         * error with errno 0. */
        if (err == SSL_ERROR_ZERO_RETURN || (err == SSL_ERROR_SYSCALL && errno == 0)) return TLS_EOF;
        if (err != SSL_ERROR_WANT_READ && err != SSL_ERROR_WANT_WRITE) return TLS_FAIL;
        int w = wait_job(t->fd, err == SSL_ERROR_WANT_WRITE ? POLLOUT : POLLIN, deadline, job);
        if (w < 0) return w;
    }
}

static void ws_live_free(struct ws_live *s);

void tls_close(struct tls *t) {
    ws_live_free(t->live);
    if (t->fd >= 0) {
        pthread_mutex_lock(&g_conn_mu);
        if (t->fd == g_live_fd) g_live_fd = -1;
        pthread_mutex_unlock(&g_conn_mu);
    }
    if (t->ssl) {
        /* TLS 1.3 tickets arrive after the handshake: take the session now. */
        SSL_SESSION *sess = SSL_get1_session(t->ssl);
        if (sess && t->sess_key[0] && SSL_SESSION_is_resumable(sess)) {
            pthread_mutex_lock(&s_sess_mu);
            if (t->pinned) {
                int i = http_sess_find(t->sess_key);
                if (i < 0) {
                    i = s_http_next;
                    s_http_next = (s_http_next + 1) % HTTP_SESS_MAX;
                }
                if (s_http_sess[i].sess) SSL_SESSION_free(s_http_sess[i].sess);
                s_http_sess[i].sess = sess;
                memcpy(s_http_sess[i].key, t->sess_key, sizeof(s_http_sess[i].key));
            } else {
                if (s_sess) SSL_SESSION_free(s_sess);
                s_sess = sess;
                memcpy(s_sess_key, t->sess_key, sizeof(s_sess_key));
            }
            pthread_mutex_unlock(&s_sess_mu);
        } else if (sess) {
            SSL_SESSION_free(sess);
        }
        SSL_set_quiet_shutdown(t->ssl, 1);
        SSL_shutdown(t->ssl);
        SSL_free(t->ssl);
    }
    if (t->fd >= 0) close(t->fd);
    memset(t, 0, sizeof(*t));
    t->fd = -1;
}

int tls_write_all(struct tls *t, const void *buf, size_t n) {
    const unsigned char *p = buf;
    /* The stall deadline restarts on every record written, so a large frame
     * on a slow uplink finishes; the hard limit still ends a peer that only
     * trickles. One record per SSL_write: without partial-write mode a
     * larger call shows no progress until it is done. A retry repeats the
     * same pointer and length, as OpenSSL requires. */
    int64_t start = now_mono_ms();
    int64_t deadline = start + IO_TIMEOUT_MS;
    while (n) {
        if (t->bg ? stop_seen() : (g_wake_reason || g_stop_main)) return -1;
        int k = SSL_write(t->ssl, p, (int)(n < 16384 ? n : 16384));
        if (k > 0) {
            p += k;
            n -= (size_t)k;
            int64_t now = now_mono_ms();
            deadline = now + IO_TIMEOUT_MS;
            if (deadline > start + WRITE_MAX_MS) deadline = start + WRITE_MAX_MS;
            continue;
        }
        int err = SSL_get_error(t->ssl, k);
        if (err == SSL_ERROR_WANT_READ || err == SSL_ERROR_WANT_WRITE) {
            int64_t left = deadline - now_mono_ms();
            if (left <= 0) return -1;
            if (wait_ssl(t, err, (int)left) <= 0) return -1;
            continue;
        }
        return -1;
    }
    return 0;
}

int tls_read_some(struct tls *t, void *buf, size_t n) {
    for (;;) {
        int k = SSL_read(t->ssl, buf, (int)n);
        if (k > 0) return k;
        int err = SSL_get_error(t->ssl, k);
        if (err == SSL_ERROR_WANT_READ || err == SSL_ERROR_WANT_WRITE) {
            if (wait_ssl(t, err, IO_TIMEOUT_MS) <= 0) return -1;
            continue;
        }
        return k;
    }
}

int b64(const unsigned char *in, int inlen, char *out, int outcap) {
    if (outcap < 4 * ((inlen + 2) / 3) + 1) return -1;
    if (EVP_EncodeBlock((unsigned char *)out, in, inlen) < 0) return -1;
    return 0;
}

int ws_handshake(struct tls *t, const struct url *u) {
    unsigned char keyraw[16];
    char keyb64[32];
    if (RAND_bytes(keyraw, 16) != 1) return -1;
    if (b64(keyraw, 16, keyb64, sizeof(keyb64)) != 0) return -1;
    char acc_in[128];
    unsigned char md[EVP_MAX_MD_SIZE];
    unsigned int mdlen = 0;
    char expect[64];
    snprintf(acc_in, sizeof(acc_in), "%s258EAFA5-E914-47DA-95CA-C5AB0DC85B11", keyb64);
    if (EVP_Digest(acc_in, strlen(acc_in), md, &mdlen, EVP_sha1(), NULL) != 1) return -1;
    if (b64(md, (int)mdlen, expect, sizeof(expect)) != 0) return -1;
    char req[1024], host[300];
    url_host_header(u, host, sizeof(host));
    int n = snprintf(req, sizeof(req),
                     "GET %s HTTP/1.1\r\n"
                     "Host: %s\r\n"
                     "Upgrade: websocket\r\n"
                     "Connection: Upgrade\r\n"
                     "Sec-WebSocket-Key: %s\r\n"
                     "Sec-WebSocket-Version: 13\r\n"
                     "User-Agent: fuse-agent/%s\r\n"
                     "\r\n",
                     u->path, host, keyb64, FUSE_AGENT_VERSION);
    if (n < 0 || n >= (int)sizeof(req)) return -1;
    if (tls_write_all(t, req, (size_t)n) != 0) return -1;
    char buf[2048];
    size_t got = 0;
    size_t hdr_end = 0;
    while (got < sizeof(buf) - 1) {
        int k = tls_read_some(t, buf + got, sizeof(buf) - 1 - got);
        if (k <= 0) return -1;
        got += (size_t)k;
        buf[got] = 0;
        char *p = strstr(buf, "\r\n\r\n");
        if (p) {
            hdr_end = (size_t)(p - buf) + 4;
            break;
        }
    }
    if (strncmp(buf, "HTTP/1.1 101", 12) != 0 && strncmp(buf, "HTTP/1.0 101", 12) != 0) return -1;
    char *acc = strcasestr(buf, "sec-websocket-accept:");
    if (!acc) return -1;
    acc += strlen("sec-websocket-accept:");
    while (*acc == ' ' || *acc == '\t') acc++;
    size_t alen = strcspn(acc, "\r\n");
    if (alen != strlen(expect) || strncmp(acc, expect, alen) != 0) return -1;
    /* Keep any bytes the server pipelined after the handshake response;
     * more than the stash would be silently lost and desync framing. */
    if (got > hdr_end) {
        size_t extra = got - hdr_end;
        if (extra > sizeof(t->pb)) return -1;
        memcpy(t->pb, buf + hdr_end, extra);
        t->pb_len = extra;
        t->pb_off = 0;
    }
    return 0;
}

/* Build the frame header: FIN|opcode, masked flag, 7/16/64-bit length, then
 * the 4-byte mask at hdr+hlen. Returns the header length. The 64-bit length
 * occupies hdr[2..9] so the mask lands at hdr[10..13]. */
size_t ws_header(int opcode, const unsigned char *mask, size_t n, unsigned char *hdr) {
    size_t hlen = 2;
    hdr[0] = (unsigned char)(0x80u | (opcode & 0xf));
    if (n < 126) {
        hdr[1] = (unsigned char)(0x80u | n);
    } else if (n <= 0xffff) {
        hdr[1] = 0x80 | 126;
        hdr[2] = (unsigned char)((n >> 8) & 0xff);
        hdr[3] = (unsigned char)(n & 0xff);
        hlen = 4;
    } else {
        hdr[1] = 0x80 | 127;
        memset(hdr + 2, 0, 4);
        hdr[6] = (unsigned char)((n >> 24) & 0xff);
        hdr[7] = (unsigned char)((n >> 16) & 0xff);
        hdr[8] = (unsigned char)((n >> 8) & 0xff);
        hdr[9] = (unsigned char)(n & 0xff);
        hlen = 10;
    }
    memcpy(hdr + hlen, mask, 4);
    return hlen + 4;
}

size_t ws_frame(int opcode, const unsigned char *data, size_t n, unsigned char *out) {
    unsigned char mask[8];
    if (RAND_bytes(mask, 4) != 1) return 0;
    memcpy(mask + 4, mask, 4);
    size_t hlen = ws_header(opcode, mask, n, out), i = 0;
    /* Eight bytes per step: the mask repeats every four. */
    uint64_t m, v;
    memcpy(&m, mask, 8);
    for (; i + 8 <= n; i += 8) {
        memcpy(&v, data + i, 8);
        v ^= m;
        memcpy(out + hlen + i, &v, 8);
    }
    for (; i < n; i++) out[hlen + i] = data[i] ^ mask[i & 3];
    return hlen + n;
}

/* Header and masked payload in one buffer and one SSL_write: separate
 * writes made a TLS record (and, with TCP_NODELAY, a packet) per piece. */
int ws_send(struct tls *t, int opcode, const unsigned char *data, size_t n) {
    unsigned char small[4096];
    unsigned char *buf = n + WS_HDR_MAX <= sizeof(small) ? small : malloc(n + WS_HDR_MAX);
    if (!buf) return -1;
    size_t len = ws_frame(opcode, data, n, buf);
    int rc = len ? tls_write_all(t, buf, len) : -1;
    if (buf != small) free(buf);
    return rc;
}

int ws_send_text(struct tls *t, const char *s) {
    return ws_send(t, 1, (const unsigned char *)s, strlen(s));
}

/* The same parser serves the blocking hello and the live session. Never
 * read past a frame: coalesced messages stay in the stash or SSL_pending. */
struct ws_reader {
    unsigned char hdr[WS_HDR_MAX], *payload, *acc;
    size_t hgot, len, got, acc_len;
    int acc_op, want;
};

static void reader_clear(struct ws_reader *r) {
    free(r->payload);
    free(r->acc);
}

/* One SSL_read at most. A control frame can be returned without disturbing
 * the accumulated fragments; even draining oversized frames is incremental. */
static int read_step(struct tls *t, struct ws_reader *r, char **msg, int *opcode, size_t *len) {
    unsigned char sink[4096];
    size_t hlen = 2;
    if (r->hgot >= 2) {
        int size = r->hdr[1] & 127;
        hlen += (size == 126 ? 2 : size == 127 ? 8 : 0) + ((r->hdr[1] & 128) ? 4 : 0);
    }
    int header = r->hgot < hlen;
    size_t n = header ? hlen - r->hgot : r->len - r->got;
    unsigned char *dst = header ? r->hdr + r->hgot : r->payload ? r->payload + r->got : sink;
    if (dst == sink && n > sizeof(sink)) n = sizeof(sink);
    r->want = 0;
    if (t->pb_off < t->pb_len) {
        if (n > t->pb_len - t->pb_off) n = t->pb_len - t->pb_off;
        memcpy(dst, t->pb + t->pb_off, n);
        t->pb_off += n;
    } else {
        ERR_clear_error();
        int k = SSL_read(t->ssl, dst, (int)n);
        if (k <= 0) {
            r->want = SSL_get_error(t->ssl, k);
            return r->want == SSL_ERROR_WANT_READ || r->want == SSL_ERROR_WANT_WRITE ? 0 : -1;
        }
        n = (size_t)k;
    }
    int op = r->hdr[0] & 15, masked = r->hdr[1] & 128, fin = r->hdr[0] & 128;
    if (header) {
        r->hgot += n;
        if (r->hgot < hlen) return 0;
        uint64_t size = r->hdr[1] & 127;
        if (op == 8 || ((op == 9 || op == 10) && (!fin || size > 125))) return -1;
        if (hlen == 2 && (masked || size >= 126)) return 0;
        if (size >= 126) {
            size = 0;
            for (size_t i = 2; i < hlen - (masked ? 4 : 0); i++) size = size << 8 | r->hdr[i];
        }
        if (size > WS_DRAIN_MAX) return -1;
        r->len = (size_t)size;
        r->got = 0;
        if (size <= WS_MAX && !(r->payload = malloc(r->len + 1))) return -1;
    } else {
        r->got += n;
    }
    if (r->got < r->len) return 0;
    r->hgot = 0;
    unsigned char *p = r->payload;
    r->payload = NULL;
    if (!p) {
        free(r->acc);
        r->acc = NULL;
        r->acc_len = 0;
        fprintf(stderr, "fuse-agent: skipped oversized frame\n");
        return 0;
    }
    if (masked)
        for (size_t i = 0; i < r->len; i++) p[i] ^= r->hdr[hlen - 4 + (i & 3)];
    p[r->len] = 0;
    if (op == 9 || op == 10) {
        *opcode = op;
        *msg = (char *)p;
        *len = r->len;
        return 1;
    }
    if (op > 2) {
        free(p);
        return 0;
    }
    if ((op == 0) != (r->acc != NULL) || r->acc_len + r->len > WS_MAX) {
        free(p);
        return -1;
    }
    if (op) {
        r->acc_op = op;
        r->acc = p;
    } else {
        unsigned char *grown = realloc(r->acc, r->acc_len + r->len + 1);
        if (!grown) {
            free(p);
            return -1;
        }
        r->acc = grown;
        memcpy(grown + r->acc_len, p, r->len + 1);
        free(p);
    }
    r->acc_len += r->len;
    if (!fin) return 0;
    *opcode = r->acc_op;
    *msg = (char *)r->acc;
    *len = r->acc_len;
    r->acc = NULL;
    r->acc_len = 0;
    return 1;
}

char *ws_read_text(struct tls *t, int *opcode_out, size_t *n_out) {
    struct ws_reader r = {0};
    while (!g_wake_reason && !g_stop_main) {
        char *msg;
        int op;
        size_t n;
        int rc = read_step(t, &r, &msg, &op, &n);
        if (rc < 0) break;
        if (r.want && wait_ssl(t, r.want, IO_TIMEOUT_MS) <= 0) break;
        if (!rc) continue;
        if ((op == 9 || op == 10) && (!opcode_out || r.acc)) {
            int failed = op == 9 && ws_send(t, 10, (const unsigned char *)msg, n) != 0;
            free(msg);
            if (failed) break;
            continue;
        }
        if (opcode_out) *opcode_out = op;
        if (n_out) *n_out = n;
        return msg;
    }
    reader_clear(&r);
    return NULL;
}

struct ws_live {
    struct ws_reader rx;
    BIO *wire;
    const unsigned char *tx;
    size_t left;
    int64_t read_by, write_by, hard_limit;
    short retry;
};

/* Decouple TLS writes from socket pressure. OpenSSL forbids unrelated I/O
 * during a pending SSL_write retry. Encrypt one record into a bounded BIO
 * instead: while send() is blocked SSL_read can still receive cancels. */
int ws_live_open(struct tls *t) {
    struct ws_live *s = calloc(1, sizeof(*s));
    BIO *out = NULL;
    if (!s || BIO_new_bio_pair(&out, 32768, &s->wire, 1) != 1) {
        free(s);
        return -1;
    }
    SSL_set0_wbio(t->ssl, out);
    t->live = s;
    return 0;
}

static void ws_live_free(struct ws_live *s) {
    if (!s) return;
    reader_clear(&s->rx);
    BIO_free(s->wire);
    free(s);
}

int ws_live_partial(const struct tls *t) {
    const struct ws_reader *r = &t->live->rx;
    return r->hgot || r->acc || SSL_has_pending(t->ssl);
}

void ws_live_write(struct tls *t, const unsigned char *buf, size_t n) {
    struct ws_live *s = t->live;
    s->tx = buf;
    s->left = n;
    int64_t now = now_mono_ms();
    s->hard_limit = now + WRITE_MAX_MS;
    s->write_by = now + IO_TIMEOUT_MS;
}

/* No second record until the first has reached the socket. In particular a
 * coalesced queue batch is not committed just because SSL_write accepted it. */
static int write_step(struct tls *t, short ready) {
    struct ws_live *s = t->live;
    if (!BIO_ctrl_pending(s->wire) && s->left && (ready & (s->retry ? s->retry : POLLOUT))) {
        ERR_clear_error();
        int k = SSL_write(t->ssl, s->tx, (int)(s->left < 16384 ? s->left : 16384));
        if (k <= 0) {
            int err = SSL_get_error(t->ssl, k);
            if (err != SSL_ERROR_WANT_READ && err != SSL_ERROR_WANT_WRITE) return -1;
            s->retry = err == SSL_ERROR_WANT_READ ? POLLIN : POLLOUT;
        } else {
            s->tx += k;
            s->left -= (size_t)k;
            s->retry = 0;
        }
    }
    char *cipher;
    int n = BIO_nread0(s->wire, &cipher);
    if (n > 0 && (ready & POLLOUT)) {
        ssize_t sent = send(t->fd, cipher, (size_t)n, MSG_NOSIGNAL);
        if (sent < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)) return 0;
        if (sent <= 0 || BIO_nread(s->wire, &cipher, (int)sent) != sent) return -1;
        s->write_by = now_mono_ms() + IO_TIMEOUT_MS;
    }
    if (!BIO_ctrl_pending(s->wire) && !s->left) {
        s->tx = NULL;
        s->hard_limit = s->write_by = 0;
    }
    return 0;
}

int ws_live_step(struct tls *t, int wait_ms, char **msg, int *opcode, size_t *len) {
    struct ws_live *s = t->live;
    *msg = NULL;
    int64_t now = now_mono_ms();
    int64_t limits[] = {s->read_by, s->write_by, s->hard_limit};
    for (int i = 0; i < 3; i++) {
        if (!limits[i]) continue;
        if (limits[i] <= now) return -1;
        if (limits[i] - now < wait_ms) wait_ms = (int)(limits[i] - now);
    }
    /* Only a TLS handshake can require a write retry with an empty BIO.
     * Repeat it with the identical buffer before doing any other SSL I/O. */
    short rx_event = s->rx.want == SSL_ERROR_WANT_WRITE ? POLLOUT : POLLIN;
    short events = s->retry ? s->retry : rx_event;
    if (BIO_ctrl_pending(s->wire) || (s->left && !s->retry)) events |= POLLOUT;
    int buffered = !s->retry && (t->pb_off < t->pb_len || SSL_pending(t->ssl));
    struct pollfd p[] = {{t->fd, events, 0}, {g_wake_rd, POLLIN, 0}, {g_main_stop_rd, POLLIN, 0}};
    int rc = poll(p, 3, buffered ? 0 : wait_ms);
    if (rc < 0) return errno == EINTR ? s->tx != NULL : -1;
    if (p[1].revents & POLLIN) consume_wake();
    if (p[2].revents & POLLIN) record_main_stop();
    short ready = p[0].revents;
    if (g_stop_main || g_wake_reason || (ready & (POLLERR | POLLHUP | POLLNVAL))) return -1;
    if (!s->retry && (buffered || (ready & rx_event))) {
        if (read_step(t, &s->rx, msg, opcode, len) < 0) return -1;
        if (!s->rx.want) s->read_by = s->rx.hgot || s->rx.acc ? now_mono_ms() + IO_TIMEOUT_MS : 0;
        /* SSL_read may itself have produced handshake traffic. */
        if (!s->write_by && BIO_ctrl_pending(s->wire)) s->write_by = now_mono_ms() + IO_TIMEOUT_MS;
    }
    if (write_step(t, ready) < 0) return -1;
    return s->tx != NULL;
}
