/* The http op against a local TLS server: bad arguments are refused before
 * any connection, the response arrives as ordered base64 chunks ahead of
 * the result, max_bytes and cancel end the read, a certificate for
 * another name is refused even though the address is pinned, and the hello
 * offers ALPN http/1.1 and no session ticket. The next op to the same
 * host, address and port resumes the session the server offered. With a
 * proxy the op logs in to a local SOCKS5 server and asks it for the pinned
 * address; a wrong password or a dead proxy is "proxy failed". */
#include "../src/agent.h"
#include "../src/httpop.h"
#include "../src/jobs.h"
#include "../src/outq.h"
#include "../src/reconnect.h"
#include <arpa/inet.h>
#include <assert.h>
#include <netinet/in.h>
#include <openssl/evp.h>
#include <openssl/pem.h>
#include <openssl/ssl.h>
#include <openssl/x509.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <sys/socket.h>
#include <time.h>

#define BODY 100000

static SSL_CTX *g_sctx;
static int g_listen, g_port, g_timeout_ms = 10000, g_keep;
static int g_ticket = -1, g_psk = -1, g_reused = -1;
static char g_alpn[32];

/* What the last client hello offered: a session ticket, a session to resume,
 * and its ALPN list (one protocol: two bytes of list length, one of name
 * length, the name). */
static int hello_cb(SSL *s, int *alert, void *arg) {
    const unsigned char *p;
    size_t n;
    (void)alert;
    (void)arg;
    g_ticket = SSL_client_hello_get0_ext(s, TLSEXT_TYPE_session_ticket, &p, &n);
    g_psk = SSL_client_hello_get0_ext(s, TLSEXT_TYPE_psk, &p, &n);
    g_alpn[0] = 0;
    if (SSL_client_hello_get0_ext(s, TLSEXT_TYPE_application_layer_protocol_negotiation, &p, &n) && n > 3 &&
        n - 3 < sizeof(g_alpn)) {
        memcpy(g_alpn, p + 3, n - 3);
        g_alpn[n - 3] = 0;
    }
    return SSL_CLIENT_HELLO_SUCCESS;
}

static unsigned char body_at(size_t i) {
    return (unsigned char)(i * 7 + (i >> 8)); /* every byte value, NUL included */
}

/* One connection at a time: read the request head, send BODY bytes, then
 * close, or for "GET /hold" wait for the client to go away. */
static void *server(void *unused) {
    (void)unused;
    for (;;) {
        int fd = accept(g_listen, NULL, NULL);
        if (fd < 0) return NULL;
        SSL *s = SSL_new(g_sctx);
        SSL_set_fd(s, fd);
        if (SSL_accept(s) == 1) {
            g_reused = SSL_session_reused(s);
            char req[512] = {0};
            size_t got = 0;
            while (got < sizeof(req) - 1) {
                int k = SSL_read(s, req + got, (int)(sizeof(req) - 1 - got));
                if (k <= 0) break;
                got += (size_t)k;
                req[got] = 0;
                if (strstr(req, "\r\n\r\n")) break;
            }
            if (!strncmp(req, "GET /keep ", 10) || !strncmp(req, "GET /dup ", 9) || !strncmp(req, "GET /extra ", 11)) {
                /* Split the length across records. Only a second request on
                 * this very socket gets '2'. /stale closes without a byte. */
                const char *first = "HTTP/1.1 200 OK\r\nContent-Le";
                const char *last = "ngth: 1\r\n\r\n1";
                if (!strncmp(req, "GET /dup ", 9)) last = "ngth: 1\r\nContent-Length: 1\r\n\r\n1";
                if (!strncmp(req, "GET /extra ", 11)) last = "ngth: 1\r\n\r\n1extra";
                SSL_write(s, first, (int)strlen(first));
                SSL_write(s, last, (int)strlen(last));
                int n = SSL_read(s, req, sizeof(req));
                if (n >= 10 && !memcmp(req, "GET /keep ", 10)) {
                    const char *second = "HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 1\r\n\r\n2";
                    SSL_write(s, second, (int)strlen(second));
                }
                SSL_shutdown(s);
                SSL_free(s);
                close(fd);
                continue;
            }
            unsigned char *b = malloc(BODY);
            for (size_t i = 0; i < BODY; i++) b[i] = body_at(i);
            SSL_write(s, b, BODY);
            free(b);
            if (!strncmp(req, "GET /hold", 9)) {
                while (SSL_read(s, req, sizeof(req)) > 0) {
                }
            }
            SSL_shutdown(s);
        }
        SSL_free(s);
        close(fd);
    }
}

/* A one-connection-at-a-time SOCKS5 server for user "u", password "p": it
 * records the CONNECT target, connects there and relays both ways. */
static int g_socks, g_socks_port;
static char g_socks_target[64];

static int read_n(int fd, unsigned char *b, size_t n) {
    for (size_t got = 0; got < n;) {
        ssize_t k = read(fd, b + got, n - got);
        if (k <= 0) return -1;
        got += (size_t)k;
    }
    return 0;
}

static void *socks_server(void *unused) {
    (void)unused;
    for (;;) {
        int fd = accept(g_socks, NULL, NULL);
        if (fd < 0) return NULL;
        unsigned char b[600];
        int up = -1;
        if (read_n(fd, b, 2) || b[0] != 5 || read_n(fd, b + 2, b[1]) || !memchr(b + 2, 2, b[1])) goto done;
        if (write(fd, "\x05\x02", 2) != 2) goto done;
        if (read_n(fd, b, 2) || read_n(fd, b + 2, (size_t)b[1] + 1)) goto done;
        size_t ulen = b[1], plen = b[2 + ulen];
        char user[256], pass[256];
        memcpy(user, b + 2, ulen);
        user[ulen] = 0;
        if (read_n(fd, (unsigned char *)pass, plen)) goto done;
        pass[plen] = 0;
        int good = !strcmp(user, "u") && !strcmp(pass, "p");
        if (write(fd, good ? "\x01\x00" : "\x01\x01", 2) != 2 || !good || read_n(fd, b, 4) || b[3] != 1 || read_n(fd, b + 4, 6)) goto done;
        struct sockaddr_in to = {.sin_family = AF_INET};
        memcpy(&to.sin_addr, b + 4, 4);
        memcpy(&to.sin_port, b + 8, 2);
        char ip[INET_ADDRSTRLEN];
        inet_ntop(AF_INET, &to.sin_addr, ip, sizeof(ip));
        snprintf(g_socks_target, sizeof(g_socks_target), "%s:%d", ip, ntohs(to.sin_port));
        up = socket(AF_INET, SOCK_STREAM, 0);
        if (connect(up, (struct sockaddr *)&to, sizeof(to)) != 0) goto done;
        /* The reply's bound address as a name, which the client must skip. */
        if (write(fd, "\x05\x00\x00\x03\x04host\x00\x00", 11) != 11) goto done;
        struct pollfd p[2] = {{fd, POLLIN, 0}, {up, POLLIN, 0}};
        while (poll(p, 2, 5000) > 0) {
            int from = (p[0].revents & (POLLIN | POLLHUP)) ? 0 : 1;
            ssize_t k = read(p[from].fd, b, sizeof(b));
            if (k <= 0 || write(p[1 - from].fd, b, (size_t)k) != k) break;
        }
    done:
        if (up >= 0) close(up);
        close(fd);
    }
}

static cJSON *g_proxy;

struct reply {
    unsigned char *data; /* every chunk, decoded, in queue order */
    size_t n;
    int chunks;
    int ok;
    char out[16], error[32];
};

/* Run one job and take its frames off the queue. */
static struct reply run(const char *id, const char *ip, const char *host, int port, const char *req_b64,
                        int max_bytes, struct job *job) {
    cJSON *msg = cJSON_CreateObject();
    cJSON_AddStringToObject(msg, "id", id);
    if (ip) cJSON_AddStringToObject(msg, "ip", ip);
    if (host) cJSON_AddStringToObject(msg, "host", host);
    cJSON_AddNumberToObject(msg, "port", port);
    if (req_b64) cJSON_AddStringToObject(msg, "req", req_b64);
    if (max_bytes) cJSON_AddNumberToObject(msg, "max_bytes", max_bytes);
    if (g_proxy) cJSON_AddItemToObject(msg, "proxy", cJSON_Duplicate(g_proxy, 1));
    if (g_keep) cJSON_AddBoolToObject(msg, "keep", 1);
    cJSON_AddNumberToObject(msg, "timeout_ms", g_timeout_ms);
    http_op(NULL, id, msg, job);
    cJSON_Delete(msg);

    struct reply r;
    memset(&r, 0, sizeof(r));
    r.data = malloc(BODY + 3);
    assert(g_out_n >= 1);
    while (g_out_n) {
        struct out_frame *f = &g_outq[g_out_head];
        for (size_t i = 0; i < f->n; i++) assert(f->data[i] >= 0x20);
        cJSON *o = cJSON_ParseWithLength((const char *)f->data, f->n);
        assert(o && !strcmp(json_cstr(o, "id", ""), id) && json_int(o, "v", 0) == 1);
        if (g_out_n > 1) {
            /* Chunks first, each at most HTTP_CHUNK raw bytes. */
            const char *d = json_cstr(o, "data", "");
            size_t len = strlen(d), pad = 0;
            assert(!strcmp(json_cstr(o, "t", ""), "chunk") && !strcmp(json_cstr(o, "stream", ""), "b64"));
            assert(len && len % 4 == 0 && len <= 4 * ((HTTP_CHUNK + 2) / 3));
            if (d[len - 1] == '=') pad++;
            if (d[len - 2] == '=') pad++;
            assert(r.n + len / 4 * 3 <= BODY + 3);
            assert(EVP_DecodeBlock(r.data + r.n, (const unsigned char *)d, (int)len) == (int)(len / 4 * 3));
            r.n += len / 4 * 3 - pad;
            r.chunks++;
        } else {
            /* The result is the last frame of the job. */
            assert(!strcmp(json_cstr(o, "t", ""), "res"));
            r.ok = json_bool(o, "ok");
            assert(json_int(o, "exit", -1) == (r.ok ? 0 : 1));
            snprintf(r.out, sizeof(r.out), "%s", json_cstr(o, "out", ""));
            snprintf(r.error, sizeof(r.error), "%s", json_cstr(o, "error", ""));
        }
        cJSON_Delete(o);
        free(f->data);
        g_out_head = (g_out_head + 1) % OUT_QMAX;
        g_out_n--;
    }
    return r;
}

static void refused(const char *ip, const char *host, int port, const char *req_b64) {
    struct reply r = run("bad", ip, host, port, req_b64, 0, NULL);
    assert(!r.ok && r.chunks == 0 && !strcmp(r.error, "invalid args"));
    free(r.data);
}

static void *cancel_soon(void *arg) {
    struct job *job = arg;
    struct timespec d = {0, 300 * 1000000L};
    nanosleep(&d, NULL);
    pthread_mutex_lock(&g_job_mu);
    job->cancel = 1;
    pthread_mutex_unlock(&g_job_mu);
    return NULL;
}

static struct reply keep_request(const char *path, const char *extra, struct job *job) {
    char req[256], enc[512];
    int n = snprintf(req, sizeof(req), "GET /%s HTTP/1.1\r\nHost: fuse.test\r\nconnection: keep-alive\r\n%s\r\n", path, extra);
    assert(n > 0 && n < (int)sizeof(req));
    assert(EVP_EncodeBlock((unsigned char *)enc, (unsigned char *)req, n) > 0);
    return run("reuse", "127.0.0.1", "fuse.test", g_port, enc, 0, job);
}

static void not_reusable(const char *path, const char *extra) {
    struct job job = {0};
    pthread_t th;
    assert(pthread_create(&th, NULL, cancel_soon, &job) == 0);
    struct reply r = keep_request(path, extra, &job);
    pthread_join(th, NULL);
    /* Still waiting on the held socket instead of parking it. */
    assert(!r.ok && !strcmp(r.error, "cancelled") && r.n && r.data[r.n - 1] == '1');
    free(r.data);
}

static void body_matches(const struct reply *r, size_t n) {
    assert(r->n == n);
    for (size_t i = 0; i < n; i++) assert(r->data[i] == body_at(i));
}

int main(void) {
    signal(SIGPIPE, SIG_IGN);
    /* A self-signed certificate for fuse.test, trusted through SSL_CERT_FILE
     * (the connector's own trust path), served on a loopback port. */
    EVP_PKEY *key = EVP_EC_gen("P-256");
    X509 *cert = X509_new();
    X509_set_version(cert, 2);
    ASN1_INTEGER_set(X509_get_serialNumber(cert), 1);
    X509_gmtime_adj(X509_getm_notBefore(cert), -60);
    X509_gmtime_adj(X509_getm_notAfter(cert), 3600);
    X509_set_pubkey(cert, key);
    X509_NAME_add_entry_by_txt(X509_get_subject_name(cert), "CN", MBSTRING_ASC, (unsigned char *)"fuse.test", -1, -1, 0);
    X509_set_issuer_name(cert, X509_get_subject_name(cert));
    assert(X509_sign(cert, key, EVP_sha256()));
    char pem[] = "/tmp/fuse-httpop-test-XXXXXX";
    int pfd = mkstemp(pem);
    assert(pfd >= 0);
    FILE *f = fdopen(pfd, "w");
    assert(f && PEM_write_X509(f, cert) == 1);
    fclose(f);
    setenv("SSL_CERT_FILE", pem, 1);
    g_sctx = SSL_CTX_new(TLS_server_method());
    assert(SSL_CTX_use_certificate(g_sctx, cert) == 1 && SSL_CTX_use_PrivateKey(g_sctx, key) == 1);
    g_listen = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in sa = {.sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
    socklen_t slen = sizeof(sa);
    assert(bind(g_listen, (struct sockaddr *)&sa, sizeof(sa)) == 0 && listen(g_listen, 4) == 0);
    assert(getsockname(g_listen, (struct sockaddr *)&sa, &slen) == 0);
    g_port = ntohs(sa.sin_port);
    pthread_t th;
    assert(pthread_create(&th, NULL, server, NULL) == 0);

    /* "GET / HTTP/1.1\r\nConnection: close\r\n\r\n" and the /hold variant. */
    const char *get = "R0VUIC8gSFRUUC8xLjENCkNvbm5lY3Rpb246IGNsb3NlDQoNCg==";
    const char *hold = "R0VUIC9ob2xkIEhUVFAvMS4xDQpDb25uZWN0aW9uOiBjbG9zZQ0KDQo=";

    /* Arguments: only a literal address, a sane host and port, and strict
     * base64 of 1..HTTP_REQ_MAX bytes. */
    refused("localhost", "fuse.test", g_port, get);
    refused("127.1", "fuse.test", g_port, get);
    refused("127.0.0.1 ", "fuse.test", g_port, get);
    refused(NULL, "fuse.test", g_port, get);
    refused("127.0.0.1", NULL, g_port, get);
    refused("127.0.0.1", "fuse.test", 0, get);
    refused("127.0.0.1", "fuse.test", 65536, get);
    refused("127.0.0.1", "fuse.test", g_port, NULL);
    refused("127.0.0.1", "fuse.test", g_port, "");
    refused("127.0.0.1", "fuse.test", g_port, "R0VU IC8=");
    refused("127.0.0.1", "fuse.test", g_port, "R0=UIC8=");
    refused("127.0.0.1", "fuse.test", g_port, "R0VUIC8");
    char longhost[256];
    memset(longhost, 'a', 254);
    longhost[254] = 0;
    refused("127.0.0.1", longhost, g_port, get);
    size_t big = 4 * ((HTTP_REQ_MAX + 1 + 2) / 3);
    char *over = malloc(big + 1);
    memset(over, 'A', big); /* HTTP_REQ_MAX + 2 bytes */
    over[big] = 0;
    refused("127.0.0.1", "fuse.test", g_port, over);
    memcpy(over + big - 4, "AAA=", 4); /* HTTP_REQ_MAX + 1 bytes: just over */
    refused("127.0.0.1", "fuse.test", g_port, over);
    free(over);

    /* The job dispatcher knows the op. */
    cJSON *job = cJSON_Parse("{\"v\":1,\"t\":\"job\",\"id\":\"viajob\",\"op\":\"http\",\"host\":\"fuse.test\",\"ip\":\"fuse.test\"}");
    handle_job(NULL, job);
    cJSON_Delete(job);
    assert(g_out_n == 1 && memmem(g_outq[g_out_head].data, g_outq[g_out_head].n, "invalid args", 12));
    free(g_outq[g_out_head].data);
    g_out_head = (g_out_head + 1) % OUT_QMAX;
    g_out_n--;

    /* The whole body, in order, across several chunks, then "eof". The
     * first hello offers ALPN http/1.1 and no session ticket, as a browser's
     * does (Yahoo search answers OpenSSL's default hello with HTTP 500), and
     * no session to resume. */
    SSL_CTX_set_client_hello_cb(g_sctx, hello_cb, NULL);
    struct reply r = run("eof", "127.0.0.1", "fuse.test", g_port, get, 0, NULL);
    assert(r.ok && !strcmp(r.out, "eof") && !r.error[0]);
    assert(r.chunks > 1);
    assert(g_ticket == 0 && !strcmp(g_alpn, "http/1.1") && g_psk == 0 && g_reused == 0);
    body_matches(&r, BODY);
    free(r.data);

    /* max_bytes stops the read exactly there. The op resumes the session
     * the server's ticket offered, with the same ALPN and still no ticket. */
    r = run("max", "127.0.0.1", "fuse.test", g_port, get, 50000, NULL);
    assert(r.ok && !strcmp(r.out, "max"));
    assert(g_reused == 1 && g_psk == 1 && g_ticket == 0 && !strcmp(g_alpn, "http/1.1"));
    body_matches(&r, 50000);
    free(r.data);

    /* The pinned address does not replace the hostname check. */
    r = run("name", "127.0.0.1", "other.test", g_port, get, 0, NULL);
    assert(!r.ok && r.chunks == 0 && !strcmp(r.error, "tls failed"));
    free(r.data);

    /* A cancel ends a read the server never closes; relayed bytes stay. */
    assert(job_admit("cancel"));
    pthread_t canceller;
    assert(pthread_create(&canceller, NULL, cancel_soon, job_reserve("cancel")) == 0);
    int64_t t0 = now_mono_ms();
    r = run("cancel", "127.0.0.1", "fuse.test", g_port, hold, 0, job_reserve("cancel"));
    assert(!r.ok && !strcmp(r.error, "cancelled"));
    assert(now_mono_ms() - t0 < 2000);
    body_matches(&r, BODY);
    free(r.data);
    pthread_join(canceller, NULL);

    /* So does the deadline (clamped up to one second). */
    g_timeout_ms = 1;
    t0 = now_mono_ms();
    r = run("slow", "127.0.0.1", "fuse.test", g_port, hold, 0, NULL);
    assert(!r.ok && !strcmp(r.error, "timed out"));
    assert(now_mono_ms() - t0 >= 900 && now_mono_ms() - t0 < 2000);
    body_matches(&r, BODY);
    free(r.data);
    g_timeout_ms = 10000;

    /* Every hello, resumed ones too, offers ALPN http/1.1 and no session
     * ticket. */
    r = run("hello", "127.0.0.1", "fuse.test", g_port, get, 0, NULL);
    assert(r.ok && !strcmp(r.out, "eof") && g_ticket == 0 && !strcmp(g_alpn, "http/1.1"));
    body_matches(&r, BODY);
    free(r.data);

    /* Opt-in alone is insufficient: no credentials or ambiguous framing. */
    not_reusable("keep", "");
    g_keep = 1;
    not_reusable("keep", "aUtHoRiZaTiOn: example\r\n");
    not_reusable("dup", "");
    /* Surplus bytes are relayed, but the next request needs a new socket. */
    r = keep_request("extra", "", NULL);
    assert(r.ok && r.n >= 6 && !memcmp(r.data + r.n - 6, "1extra", 6));
    free(r.data);
    for (int i = 0; i < 3; i++) {
        r = keep_request("keep", "", NULL);
        assert(r.ok && !strcmp(r.out, "eof") && r.n && r.data[r.n - 1] == (i == 1 ? '2' : '1'));
        free(r.data);
    }
    /* The idle peer drops this request; one new connection succeeds. */
    r = keep_request("stale", "", NULL);
    assert(r.ok && !strcmp(r.out, "eof"));
    body_matches(&r, BODY);
    free(r.data);
    g_keep = 0;
    http_reap(INT64_MAX);

    /* Through a SOCKS5 proxy: it is asked for the pinned address, and the
     * certificate is still checked for the host end to end. */
    g_socks = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in ps = {.sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
    socklen_t pslen = sizeof(ps);
    assert(bind(g_socks, (struct sockaddr *)&ps, sizeof(ps)) == 0 && listen(g_socks, 4) == 0);
    assert(getsockname(g_socks, (struct sockaddr *)&ps, &pslen) == 0);
    g_socks_port = ntohs(ps.sin_port);
    pthread_t socks_th;
    assert(pthread_create(&socks_th, NULL, socks_server, NULL) == 0);
    g_proxy = cJSON_CreateObject();
    cJSON_AddStringToObject(g_proxy, "ip", "127.0.0.1");
    cJSON_AddNumberToObject(g_proxy, "port", g_socks_port);
    cJSON_AddStringToObject(g_proxy, "user", "u");
    cJSON_AddStringToObject(g_proxy, "pass", "p");
    char want[64];
    snprintf(want, sizeof(want), "127.0.0.1:%d", g_port);
    r = run("proxy", "127.0.0.1", "fuse.test", g_port, get, 0, NULL);
    assert(r.ok && !strcmp(r.out, "eof") && !strcmp(g_socks_target, want));
    body_matches(&r, BODY);
    free(r.data);
    r = run("proxyname", "127.0.0.1", "other.test", g_port, get, 0, NULL);
    assert(!r.ok && !strcmp(r.error, "tls failed"));
    free(r.data);
    cJSON_ReplaceItemInObject(g_proxy, "pass", cJSON_CreateString("wrong"));
    r = run("proxypass", "127.0.0.1", "fuse.test", g_port, get, 0, NULL);
    assert(!r.ok && r.chunks == 0 && !strcmp(r.error, "proxy failed"));
    free(r.data);
    /* A proxy given by name, or with no address, is refused before any connection. */
    cJSON_ReplaceItemInObject(g_proxy, "ip", cJSON_CreateString("localhost"));
    refused("127.0.0.1", "fuse.test", g_port, get);
    cJSON_DeleteItemFromObject(g_proxy, "ip");
    refused("127.0.0.1", "fuse.test", g_port, get);
    cJSON_Delete(g_proxy);
    g_proxy = cJSON_CreateString("socks5://127.0.0.1:1");
    refused("127.0.0.1", "fuse.test", g_port, get);
    cJSON_Delete(g_proxy);
    /* A proxy that is not there. */
    shutdown(g_socks, SHUT_RDWR);
    close(g_socks);
    pthread_join(socks_th, NULL);
    g_proxy = cJSON_CreateObject();
    cJSON_AddStringToObject(g_proxy, "ip", "127.0.0.1");
    cJSON_AddNumberToObject(g_proxy, "port", g_socks_port);
    r = run("proxygone", "127.0.0.1", "fuse.test", g_port, get, 0, NULL);
    assert(!r.ok && r.chunks == 0 && !strcmp(r.error, "proxy failed"));
    free(r.data);
    cJSON_Delete(g_proxy);
    g_proxy = NULL;

    shutdown(g_listen, SHUT_RDWR);
    close(g_listen);
    pthread_join(th, NULL);
    r = run("gone", "127.0.0.1", "fuse.test", g_port, get, 0, NULL);
    assert(!r.ok && r.chunks == 0 && !strcmp(r.error, "connect failed"));
    free(r.data);
    unlink(pem);
    puts("test_httpop: OK");
    return 0;
}
