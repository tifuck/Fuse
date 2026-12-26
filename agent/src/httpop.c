/* Fuse connector: the http op - a pinned TLS pipe for the server's
 * web search and page fetch requests. The server resolved and vetted the
 * address and builds and parses the HTTP itself. */
#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>

#include <openssl/evp.h>

#include "agent.h"
#include "httpop.h"
#include "net.h"
#include "outq.h"
#include "reconnect.h"
#include "xfer.h"

static int clamp(int v, int lo, int hi) {
    return v < lo ? lo : v > hi ? hi : v;
}

/* Standard padded base64 into a malloc'd buffer of 1..max bytes, else NULL.
 * Checked here first: EVP_DecodeBlock skips whitespace, takes '=' anywhere
 * and counts the padding as decoded bytes. */
static unsigned char *unb64(const char *s, size_t max, size_t *n_out) {
    size_t len = strlen(s), pad = 0;
    if (!len || len % 4 || len > 4 * ((max + 2) / 3)) return NULL;
    if (s[len - 1] == '=') pad++;
    if (s[len - 2] == '=') pad++;
    for (size_t i = 0; i < len - pad; i++) {
        char c = s[i];
        if (!((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '+' || c == '/'))
            return NULL;
    }
    unsigned char *out = malloc(len / 4 * 3);
    if (!out) return NULL;
    int k = EVP_DecodeBlock(out, (const unsigned char *)s, (int)len);
    if (k < 0 || (size_t)k - pad > max) {
        free(out);
        return NULL;
    }
    *n_out = (size_t)k - pad;
    return out;
}

static const char *io_error(int rc, const char *fail) {
    return rc == TLS_TIMEOUT    ? "timed out"
           : rc == TLS_CANCELLED ? "cancelled"
           : rc == TLS_HANDSHAKE ? "tls failed"
           : rc == TLS_PROXY     ? "proxy failed"
                                 : fail;
}

union addr {
    struct sockaddr sa;
    struct sockaddr_in v4;
    struct sockaddr_in6 v6;
};

/* inet_pton, not a resolver: only a literal address, never a name. Its
 * length, or 0 when ip or port is not usable. */
static socklen_t literal_addr(const char *ip, int port, union addr *a) {
    memset(a, 0, sizeof(*a));
    if (port < 1 || port > 65535) return 0;
    if (inet_pton(AF_INET, ip, &a->v4.sin_addr) == 1) {
        a->v4.sin_family = AF_INET;
        a->v4.sin_port = htons((uint16_t)port);
        return sizeof(a->v4);
    }
    if (inet_pton(AF_INET6, ip, &a->v6.sin6_addr) == 1) {
        a->v6.sin6_family = AF_INET6;
        a->v6.sin6_port = htons((uint16_t)port);
        return sizeof(a->v6);
    }
    return 0;
}

/* Strict reuse filter only. Parse a private copy, never the bytes relayed
 * to h11. A request (host set) returns zero; a response its body length.
 * Anything ambiguous, including folded fields or duplicate framing, opts out. */
#define HEAD_MAX 16384
static int keep_head(char *head, size_t n, const char *host, int port) {
    if (memchr(head, 0, n)) return -1;
    head[n] = 0;
    char *line = head;
    int length = -1, connection = 0, authority = 0;
    for (;;) {
        char *end = strstr(line, "\r\n");
        if (!end) return -1;
        *end = 0;
        for (char *p = line; p < end; p++)
            if (*p < ' ' || *p > '~') return -1;
        if (line == head) {
            if (host) {
                if (strncmp(line, "GET /", 5) || end - line < 14 || strchr(line + 4, ' ') != end - 9 ||
                    strcmp(end - 9, " HTTP/1.1")) return -1;
            } else if (strncmp(line, "HTTP/1.1 200 ", 13)) return -1;
        } else if (!*line) {
            if (end + 2 != head + n) return -1;
            return host ? (authority && connection && length <= 0 ? 0 : -1) : length;
        } else {
            char *colon = line + strspn(line, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-");
            if (colon == line || *colon != ':') return -1;
            *colon = 0;
            char *v = colon + 1;
            while (*v == ' ') v++;
            char *tail = end;
            while (tail > v && tail[-1] == ' ') *--tail = 0;
            if (!strcasecmp(line, "Transfer-Encoding") || !strcasecmp(line, "Upgrade") ||
                !strcasecmp(line, "Proxy-Connection") || !strcasecmp(line, "Trailer")) return -1;
            if (!strcasecmp(line, "Connection")) {
                if (connection++ || strcasecmp(v, "keep-alive")) return -1;
            } else if (!strcasecmp(line, "Content-Length")) {
                if (length >= 0 || !*v || tail - v > 8) return -1;
                length = 0;
                for (; *v; v++) {
                    if (*v < '0' || *v > '9') return -1;
                    length = length * 10 + (*v - '0');
                    if (length > HTTP_MAX_BYTES) return -1;
                }
            } else if (host && !strcasecmp(line, "Host")) {
                char full[264];
                snprintf(full, sizeof(full), "%s:%d", host, port);
                if (authority++ || (strcasecmp(v, host) && strcasecmp(v, full))) return -1;
            } else if (host && (!strcasecmp(line, "Authorization") || !strcasecmp(line, "Proxy-Authorization") ||
                                !strcasecmp(line, "Expect"))) return -1;
        }
        line = end + 2;
    }
}

/* One process per profile. Each job carries its session's generation from
 * admission. Include the exact SOCKS route without retaining credentials. */
#define IDLE_MAX 8
#define IDLE_MS 10000
struct route {
    uint64_t gen;
    unsigned char digest[32];
};
static int route_key(struct route *key, const char *host, const char *ip, int port, cJSON *pj) {
    char buf[1024];
    int n = snprintf(buf, sizeof(buf), "%s%c%s%c%d%c%s%c%d%c%s%c%s", host, 0, ip, 0, port, 0,
                     json_cstr(pj, "ip", ""), 0, json_int(pj, "port", 0), 0,
                     json_cstr(pj, "user", ""), 0, json_cstr(pj, "pass", ""));
    int ok = n > 0 && (size_t)n < sizeof(buf) && EVP_Digest(buf, (size_t)n, key->digest, NULL, EVP_sha256(), NULL) == 1;
    OPENSSL_cleanse(buf, sizeof(buf));
    return ok;
}

static pthread_mutex_t idle_mu = PTHREAD_MUTEX_INITIALIZER;
static struct idle {
    struct route key;
    struct tls conn;
    int64_t expires;
} idle[IDLE_MAX];

void http_reap(int64_t now_ms) {
    pthread_mutex_lock(&idle_mu);
    for (int i = 0; i < IDLE_MAX; i++)
        if (idle[i].conn.ssl && idle[i].expires <= now_ms) tls_close(&idle[i].conn);
    pthread_mutex_unlock(&idle_mu);
}

/* An unsolicited record, buffered plaintext, or FIN disqualifies a socket
 * both when parked and just before sending a new request. */
static int quiet(struct tls *c) {
    struct pollfd p = {c->fd, POLLIN, 0};
    return !SSL_has_pending(c->ssl) && !SSL_get_shutdown(c->ssl) && poll(&p, 1, 0) == 0;
}

static int take_idle(const struct route *key, struct tls *c) {
    if (key->gen != xfer_generation()) return 0;
    pthread_mutex_lock(&idle_mu);
    for (int i = 0; i < IDLE_MAX; i++) {
        struct idle *slot = &idle[i];
        if (slot->conn.ssl && slot->key.gen == key->gen && !memcmp(slot->key.digest, key->digest, sizeof(key->digest))) {
            *c = slot->conn;
            slot->conn = (struct tls){.fd = -1};
            int fresh = slot->expires > now_mono_ms();
            pthread_mutex_unlock(&idle_mu);
            if (fresh && quiet(c)) return 1;
            tls_close(c);
            return 0;
        }
    }
    pthread_mutex_unlock(&idle_mu);
    return 0;
}

static void put_idle(const struct route *key, struct tls *c, int64_t deadline, struct job *job) {
    if (!quiet(c)) return;
    pthread_mutex_lock(&idle_mu);
    int64_t now = now_mono_ms();
    if (now < deadline && !job_cancelled(job) && key->gen == xfer_generation()) {
        struct idle *slot = idle;
        for (int i = 1; i < IDLE_MAX; i++)
            if (!idle[i].conn.ssl || idle[i].expires < slot->expires) slot = &idle[i];
        if (slot->conn.ssl) tls_close(&slot->conn);
        *slot = (struct idle){*key, *c, now + IDLE_MS};
        *c = (struct tls){.fd = -1};
    }
    pthread_mutex_unlock(&idle_mu);
}

void http_op(struct tls *t, const char *id, cJSON *msg, struct job *job) {
    const char *host = json_cstr(msg, "host", "");
    const char *ip = json_cstr(msg, "ip", "");
    int port = json_int(msg, "port", 443);
    int max_bytes = clamp(json_int(msg, "max_bytes", 1048576), 1, HTTP_MAX_BYTES);
    int64_t deadline = now_mono_ms() + clamp(json_int(msg, "timeout_ms", 15000), 1000, 60000);
    union addr addr, paddr;
    socklen_t alen = literal_addr(ip, port, &addr);
    /* An optional SOCKS5 proxy: {ip, port, user, pass}, its address literal too. */
    cJSON *pj = cJSON_GetObjectItemCaseSensitive(msg, "proxy");
    struct socks px = {0};
    if (pj && !cJSON_IsNull(pj)) {
        px.user = json_cstr(pj, "user", "");
        px.pass = json_cstr(pj, "pass", "");
        px.len = cJSON_IsObject(pj) ? literal_addr(json_cstr(pj, "ip", ""), json_int(pj, "port", 0), &paddr) : 0;
        px.sa = &paddr.sa;
        if (!px.len || strlen(px.user) > 255 || strlen(px.pass) > 255) alen = 0;
    }
    size_t hostlen = strlen(host), req_len = 0;
    unsigned char *req = alen && hostlen >= 1 && hostlen <= 253 ? unb64(json_cstr(msg, "req", ""), HTTP_REQ_MAX, &req_len) : NULL;
    unsigned char *buf = req ? malloc(HTTP_CHUNK) : NULL;
    if (!buf) {
        free(req);
        send_res(t, id, 0, 1, "", "", "invalid args");
        return;
    }
    struct tls c;
    const char *error = NULL, *end = "eof";
    char head[HEAD_MAX + 1];
    struct route key = {.gen = job ? job->xfer_gen : xfer_generation()};
    int keep = json_bool(msg, "keep") && req_len <= HEAD_MAX &&
               keep_head(memcpy(head, req, req_len), req_len, host, port) == 0 && route_key(&key, host, ip, port, pj);
    int reused = keep && take_idle(&key, &c);
    int total = 0, expected = -1;
    for (;;) {
        int rc = reused ? 0 : tls_connect_ip(&c, host, &addr.sa, alen, px.len ? &px : NULL, deadline, job);
        if (rc != 0) {
            error = io_error(rc, "connect failed");
            break;
        }
        rc = tls_write_job(&c, req, req_len, deadline, job);
        if (rc != 0) error = io_error(rc, "write failed");
        while (!error) {
            int want = max_bytes - total < HTTP_CHUNK ? max_bytes - total : HTTP_CHUNK;
            rc = tls_read_job(&c, buf, (size_t)want, deadline, job);
            if (rc <= 0) {
                if (rc != TLS_EOF) error = io_error(rc, "read failed");
                break;
            }
            if (keep && expected < 0) {
                int n = total + rc < HEAD_MAX ? total + rc : HEAD_MAX;
                memcpy(head + total, buf, (size_t)(n - total));
                int start = total > 3 ? total - 3 : 0;
                char *sep = memmem(head + start, (size_t)(n - start), "\r\n\r\n", 4);
                if (sep) {
                    int h = (int)(sep - head) + 4;
                    int len = keep_head(head, (size_t)h, NULL, 0);
                    if (len >= 0) expected = h + len;
                    else keep = 0;
                } else if (n == HEAD_MAX) keep = 0;
            }
            total += rc;
            /* h11 can cancel the job as soon as this chunk is queued. */
            if (total == expected && total < max_bytes) put_idle(&key, &c, deadline, job);
            if (send_chunk_b64(id, buf, (size_t)rc) != 0) {
                error = "read failed";
                break;
            }
            if (total >= max_bytes) end = "max";
            if (total >= max_bytes || (expected >= 0 && total >= expected)) break;
        }
        if (!reused || total || job_cancelled(job) || now_mono_ms() >= deadline) break;
        /* Stale between checkout and I/O: retry this safe GET once. */
        tls_close(&c);
        reused = 0;
        error = NULL;
    }
    tls_close(&c);
    free(buf);
    free(req);
    if (error) send_res(t, id, 0, 1, "", "", error);
    else send_res(t, id, 1, 0, end, "", "");
}
