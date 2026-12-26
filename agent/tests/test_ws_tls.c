/* ws_send over real TLS: masked frames round-trip, and a frame is one
 * SSL_write (the fewest TLS records), not a header record plus a record per
 * 4 KB piece. out_flush writes small queued frames as one record.
 * ws_read_text reads a large server frame back.
 * tls_load_ca trusts only SSL_CERT_FILE or the listed bundles, and loads
 * nothing (so the client refuses TLS) when none of them yields a cert.
 * A frame larger than the socket buffers finishes on a slow but steady
 * reader (the stall deadline restarts per record) and fails on a stalled
 * one. A background connection (tls_connect_bg, the self-update fetch)
 * leaves the session loop's wake pipe alone and gives up on a stop before
 * its timeout. Built with IO_TIMEOUT_MS=300. */
#include "../src/agent.h"
#include "../src/jobs.h"
#include "../src/lifecycle.h"
#include "../src/net.h"
#include "../src/outq.h"
#include "../src/reconnect.h"
#include <assert.h>
#include <openssl/err.h>
#include <openssl/evp.h>
#include <openssl/pem.h>
#include <openssl/x509.h>

const char *tls_load_ca(SSL_CTX *ctx, const char *const *files);
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <pthread.h>
#include <sys/socket.h>
#include <time.h>

static const size_t sizes[] = {5, 4000, 70000};
static int records = 0;

static void count_records(int write_p, int version, int content_type, const void *buf, size_t len, SSL *ssl, void *arg) {
    (void)version, (void)buf, (void)len, (void)ssl, (void)arg;
    if (!write_p && content_type == SSL3_RT_HEADER) records++;
}

static void read_n(SSL *s, unsigned char *b, size_t n) {
    size_t got = 0;
    while (got < n) {
        int k = SSL_read(s, b + got, (int)(n - got));
        assert(k > 0);
        got += (size_t)k;
    }
}

static void *server(void *arg) {
    SSL *s = arg;
    assert(SSL_accept(s) == 1);
    SSL_set_msg_callback(s, count_records);
    for (size_t f = 0; f < sizeof(sizes) / sizeof(sizes[0]); f++) {
        records = 0;
        unsigned char h[14];
        read_n(s, h, 2);
        assert(h[0] == 0x81 && (h[1] & 0x80));
        size_t n = h[1] & 0x7f, ext = n == 126 ? 2 : n == 127 ? 8 : 0;
        read_n(s, h + 2, ext + 4);
        if (ext) {
            n = 0;
            for (size_t i = 0; i < ext; i++) n = (n << 8) | h[2 + i];
        }
        assert(n == sizes[f]);
        unsigned char *p = malloc(n), *mask = h + 2 + ext;
        read_n(s, p, n);
        for (size_t i = 0; i < n; i++) assert((p[i] ^ mask[i & 3]) == (unsigned char)('a' + i % 26));
        free(p);
        int most = (int)((n + 14 + 16383) / 16384);
        if (records > most) fprintf(stderr, "frame %zu: %d records, want <= %d\n", n, records, most);
        assert(records <= most);
    }
    records = 0;
    for (int f = 0; f < 3; f++) {
        unsigned char h[6], p[16];
        read_n(s, h, 6);
        size_t n = h[1] & 0x7f;
        assert(h[0] == 0x81 && (h[1] & 0x80) && n == 7);
        read_n(s, p, n);
        for (size_t i = 0; i < n; i++) p[i] ^= h[2 + (i & 3)];
        assert(!memcmp(p, "{\"n\":", 5) && p[5] == '0' + f);
    }
    assert(records == 1);
    size_t n = 100000;
    unsigned char *out = malloc(n + 10);
    out[0] = 0x81, out[1] = 127;
    for (int i = 0; i < 8; i++) out[2 + i] = (unsigned char)(n >> (56 - 8 * i));
    for (size_t i = 0; i < n; i++) out[10 + i] = (unsigned char)('A' + i % 26);
    assert(SSL_write(s, out, (int)(n + 10)) == (int)(n + 10));
    free(out);
    return NULL;
}

#define SLOW_FRAME 300000

/* Reads one SLOW_FRAME frame 8 KB at a time, 50 ms apart: about 2 s in all,
 * each pause well inside IO_TIMEOUT_MS. */
static void *slow_server(void *arg) {
    SSL *s = arg;
    assert(SSL_accept(s) == 1);
    unsigned char b[8192];
    size_t left = SLOW_FRAME + 14;
    while (left) {
        size_t k = left < sizeof(b) ? left : sizeof(b);
        read_n(s, b, k);
        left -= k;
        nanosleep(&(struct timespec){0, 50 * 1000000L}, NULL);
    }
    return NULL;
}

/* Handshakes, then stops reading. */
static void *stalled_server(void *arg) {
    assert(SSL_accept((SSL *)arg) == 1);
    return NULL;
}

static void check_slow_write(SSL_CTX *sctx, SSL_CTX *cctx, void *(*srv)(void *), int want) {
    int sv[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv) == 0);
    int small = 16384;
    setsockopt(sv[0], SOL_SOCKET, SO_SNDBUF, &small, sizeof(small));
    setsockopt(sv[1], SOL_SOCKET, SO_RCVBUF, &small, sizeof(small));
    SSL *ss = SSL_new(sctx);
    SSL_set_fd(ss, sv[1]);
    pthread_t th;
    assert(pthread_create(&th, NULL, srv, ss) == 0);
    struct tls t;
    memset(&t, 0, sizeof(t));
    t.fd = sv[0];
    t.ssl = SSL_new(cctx);
    SSL_set_fd(t.ssl, sv[0]);
    assert(SSL_connect(t.ssl) == 1);
    fcntl(sv[0], F_SETFL, fcntl(sv[0], F_GETFL) | O_NONBLOCK);
    unsigned char *p = calloc(1, SLOW_FRAME);
    int rc = ws_send(&t, 2, p, SLOW_FRAME);
    if (rc != want) fprintf(stderr, "slow write: got %d want %d\n", rc, want);
    assert(rc == want);
    free(p);
    pthread_join(th, NULL);
    SSL_free(t.ssl);
    SSL_free(ss);
    close(sv[0]);
    close(sv[1]);
}

/* Handshakes, then sends "hi" once the client is waiting. */
static void *late_server(void *arg) {
    SSL *s = arg;
    assert(SSL_accept(s) == 1);
    nanosleep(&(struct timespec){0, 20 * 1000000L}, NULL);
    assert(SSL_write(s, "hi", 2) == 2);
    return NULL;
}

/* One read on a background connection to srv; returns tls_read_some's result. */
static int bg_read(SSL_CTX *sctx, SSL_CTX *cctx, void *(*srv)(void *), char *buf, size_t cap) {
    int sv[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv) == 0);
    SSL *ss = SSL_new(sctx);
    SSL_set_fd(ss, sv[1]);
    pthread_t th;
    assert(pthread_create(&th, NULL, srv, ss) == 0);
    struct tls t;
    memset(&t, 0, sizeof(t));
    t.fd = sv[0];
    t.bg = 1;
    t.ssl = SSL_new(cctx);
    SSL_set_fd(t.ssl, sv[0]);
    assert(SSL_connect(t.ssl) == 1);
    fcntl(sv[0], F_SETFL, fcntl(sv[0], F_GETFL) | O_NONBLOCK);
    int k = tls_read_some(&t, buf, cap);
    pthread_join(th, NULL);
    SSL_free(t.ssl);
    SSL_free(ss);
    close(sv[0]);
    close(sv[1]);
    return k;
}

static void check_bg_wait(SSL_CTX *sctx, SSL_CTX *cctx) {
    init_signal_pipes();
    char b = 1, buf[8];
    assert(write(g_wake_wr, &b, 1) == 1);
    assert(bg_read(sctx, cctx, late_server, buf, sizeof(buf)) == 2 && memcmp(buf, "hi", 2) == 0);
    b = 0;
    assert(g_wake_reason == 0 && read(g_wake_rd, &b, 1) == 1 && b == 1);

    g_stop_main = 1;
    int64_t start = now_mono_ms();
    assert(bg_read(sctx, cctx, stalled_server, buf, sizeof(buf)) == -1);
    assert(now_mono_ms() - start < IO_TIMEOUT_MS);
    g_stop_main = 0;
}

const char *session_connected(struct tls *t, int64_t *next_update_ms, int64_t *next_exec_ms, int *got_frame);

static void server_frame(SSL *s, int first, const char *text) {
    unsigned char b[127];
    size_t n = strlen(text);
    assert(n <= 125);
    b[0] = (unsigned char)first;
    b[1] = (unsigned char)n;
    memcpy(b + 2, text, n);
    assert(SSL_write(s, b, (int)n + 2) == (int)n + 2);
}

/* Read only the start of a large chunk. The cancel (fragmented around a
 * ping) and bye must arrive before the write can make any more progress. */
static void *blocked_output(void *arg) {
    SSL *s = arg;
    assert(SSL_accept(s) == 1);
    unsigned char h[2];
    read_n(s, h, 2);
    assert(h[0] == 0x81 && h[1] == 0xff);
    server_frame(s, 0x01, "{\"t\":\"can");
    server_frame(s, 0x89, "still here");
    server_frame(s, 0x80, "cel\",\"id\":\"live\"}");
    server_frame(s, 0x81, "{\"t\":\"bye\"}");
    return NULL;
}

static char *parked[2];

static void expect_text(SSL *s, const char *text) {
    unsigned char h[14];
    read_n(s, h, 2);
    assert(h[0] == 0x81 && (h[1] & 128));
    size_t n = h[1] & 127, ext = n == 127 ? 8 : n == 126 ? 2 : 0;
    read_n(s, h + 2, ext + 4);
    if (ext) {
        n = 0;
        for (size_t i = 0; i < ext; i++) n = n << 8 | h[2 + i];
    }
    assert(n == strlen(text));
    unsigned char *buf = malloc(n);
    read_n(s, buf, n);
    for (size_t i = 0; i < n; i++) assert((buf[i] ^ h[2 + ext + (i & 3)]) == (unsigned char)text[i]);
    free(buf);
}

/* A partial server message in the handshake stash must not block the
 * replay. Finish it only after the whole chunk and then its result arrive. */
static void *blocked_input(void *arg) {
    SSL *s = arg;
    assert(SSL_accept(s) == 1);
    expect_text(s, parked[0]);
    expect_text(s, parked[1]);
    assert(SSL_write(s, "\"ping\"}", 7) == 7);
    expect_text(s, "{\"v\":1,\"t\":\"pong\"}");
    server_frame(s, 0x81, "{\"t\":\"bye\"}");
    return NULL;
}

static void run_live(SSL_CTX *sctx, SSL_CTX *cctx, void *(*srv)(void *)) {
    int sv[2], small = 4096;
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv) == 0);
    assert(setsockopt(sv[0], SOL_SOCKET, SO_SNDBUF, &small, sizeof(small)) == 0);
    struct timeval timeout = {.tv_sec = 3};
    assert(setsockopt(sv[1], SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) == 0);
    SSL *ss = SSL_new(sctx);
    SSL_set_fd(ss, sv[1]);
    pthread_t th;
    assert(pthread_create(&th, NULL, srv, ss) == 0);
    struct tls t = {.fd = sv[0], .ssl = SSL_new(cctx)};
    SSL_set_fd(t.ssl, t.fd);
    assert(SSL_connect(t.ssl) == 1);
    assert(fcntl(t.fd, F_SETFL, fcntl(t.fd, F_GETFL) | O_NONBLOCK) == 0);
    if (srv == blocked_input) {
        static const unsigned char partial[] = {0x81, 12, '{', '"', 't', '"', ':'};
        memcpy(t.pb, partial, sizeof(partial));
        t.pb_len = sizeof(partial);
    }
    int64_t update = INT64_MAX, exec = INT64_MAX;
    int got = 0;
    assert(!strcmp(session_connected(&t, &update, &exec, &got), "server bye") && got);
    pthread_join(th, NULL);
    tls_close(&t);
    SSL_free(ss);
    close(sv[1]);
}

static void check_duplex(SSL_CTX *sctx, SSL_CTX *cctx) {
    struct job *job = job_reserve("live");
    static char bulk[SLOW_FRAME];
    memset(bulk, 'x', sizeof(bulk));
    assert(job && send_chunk("parked", "out", bulk, sizeof(bulk)) == 0);
    send_res(NULL, "parked", 1, 0, "", "", "");
    run_live(sctx, cctx, blocked_output);
    assert(job_cancelled(job) && g_out_n == 2);
    for (int i = 0; i < 2; i++) {
        struct out_frame *f = &g_outq[(g_out_head + i) % OUT_QMAX];
        assert(f->chunk == !i && !strcmp(f->id, "parked"));
        parked[i] = strndup((const char *)f->data, f->n);
    }
    run_live(sctx, cctx, blocked_input);
    assert(!g_out_n);
    free(parked[0]);
    free(parked[1]);
}

static void check_dial_race(void) {
    /* Linux allows one completed connection with backlog zero. Fill it so
     * the next SYN stays pending, without contacting an external address. */
    int listeners[2];
    struct sockaddr_in sa[2] = {0};
    struct addrinfo addr[2] = {0};
    for (int i = 0; i < 2; i++) {
        listeners[i] = socket(AF_INET, SOCK_STREAM, 0);
        sa[i].sin_family = AF_INET;
        sa[i].sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        socklen_t len = sizeof(sa[i]);
        assert(bind(listeners[i], (struct sockaddr *)&sa[i], len) == 0 && listen(listeners[i], 0) == 0);
        assert(getsockname(listeners[i], (struct sockaddr *)&sa[i], &len) == 0);
        addr[i].ai_family = AF_INET;
        addr[i].ai_addr = (struct sockaddr *)&sa[i];
        addr[i].ai_addrlen = len;
    }
    addr[0].ai_next = &addr[1];
    int fill = socket(AF_INET, SOCK_STREAM, 0);
    assert(connect(fill, addr[0].ai_addr, addr[0].ai_addrlen) == 0);
    assert(tcp_race(addr, 0, now_mono_ms() + 50) == -1);
    int64_t start = now_mono_ms();
    int fd = tcp_race(addr, 0, start + 2000);
    assert(fd >= 0 && now_mono_ms() - start >= CONNECT_STAGGER_MS);
    struct sockaddr_in peer;
    socklen_t len = sizeof(peer);
    assert(getpeername(fd, (struct sockaddr *)&peer, &len) == 0 && peer.sin_port == sa[1].sin_port);
    close(fd);
    close(fill);
    close(listeners[0]);
    close(listeners[1]);
}

static int store_count(SSL_CTX *ctx) {
    return sk_X509_OBJECT_num(X509_STORE_get0_objects(SSL_CTX_get_cert_store(ctx)));
}

static void check_load_ca(X509 *cert) {
    char dir[] = "/tmp/fuse-ca-test-XXXXXX", pem[64], empty[64];
    assert(mkdtemp(dir));
    snprintf(pem, sizeof(pem), "%s/ca.pem", dir);
    snprintf(empty, sizeof(empty), "%s/empty.pem", dir);
    FILE *f = fopen(pem, "w");
    assert(f && PEM_write_X509(f, cert) == 1);
    fclose(f);
    f = fopen(empty, "w");
    assert(f);
    fclose(f);
    unsetenv("SSL_CERT_FILE");

    const char *none[] = {"/nonexistent/ca.pem", empty, NULL};
    SSL_CTX *c = SSL_CTX_new(TLS_client_method());
    assert(tls_load_ca(c, none) == NULL && store_count(c) == 0);
    SSL_CTX_free(c);

    const char *later[] = {"/nonexistent/ca.pem", empty, pem, NULL};
    c = SSL_CTX_new(TLS_client_method());
    assert(tls_load_ca(c, later) == pem && store_count(c) == 1);
    SSL_CTX_free(c);

    setenv("SSL_CERT_FILE", pem, 1);
    c = SSL_CTX_new(TLS_client_method());
    const char *got = tls_load_ca(c, none);
    assert(got && strcmp(got, pem) == 0 && store_count(c) == 1);
    SSL_CTX_free(c);
    unsetenv("SSL_CERT_FILE");

    unlink(pem);
    unlink(empty);
    rmdir(dir);
}

int main(void) {
    EVP_PKEY *key = EVP_EC_gen("P-256");
    X509 *cert = X509_new();
    X509_set_version(cert, 2);
    ASN1_INTEGER_set(X509_get_serialNumber(cert), 1);
    X509_gmtime_adj(X509_getm_notBefore(cert), 0);
    X509_gmtime_adj(X509_getm_notAfter(cert), 3600);
    X509_set_pubkey(cert, key);
    X509_NAME_add_entry_by_txt(X509_get_subject_name(cert), "CN", MBSTRING_ASC, (unsigned char *)"t", -1, -1, 0);
    X509_set_issuer_name(cert, X509_get_subject_name(cert));
    assert(X509_sign(cert, key, EVP_sha256()));
    check_load_ca(cert);
    SSL_CTX *sctx = SSL_CTX_new(TLS_server_method()), *cctx = SSL_CTX_new(TLS_client_method());
    assert(SSL_CTX_use_certificate(sctx, cert) == 1 && SSL_CTX_use_PrivateKey(sctx, key) == 1);
    int sv[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv) == 0);
    SSL *ss = SSL_new(sctx);
    SSL_set_fd(ss, sv[1]);
    pthread_t th;
    assert(pthread_create(&th, NULL, server, ss) == 0);
    struct tls t;
    memset(&t, 0, sizeof(t));
    t.fd = sv[0];
    t.ssl = SSL_new(cctx);
    SSL_set_fd(t.ssl, sv[0]);
    assert(SSL_connect(t.ssl) == 1);
    for (size_t f = 0; f < sizeof(sizes) / sizeof(sizes[0]); f++) {
        unsigned char *p = malloc(sizes[f]);
        for (size_t i = 0; i < sizes[f]; i++) p[i] = (unsigned char)('a' + i % 26);
        assert(ws_send(&t, 1, p, sizes[f]) == 0);
        free(p);
    }
    for (int i = 0; i < 3; i++) {
        char f[8];
        snprintf(f, sizeof(f), "{\"n\":%d}", i);
        assert(out_enqueue(1, (const unsigned char *)f, 7) == 0);
    }
    assert(out_flush(&t) == 0 && g_out_n == 0);
    int op = 0;
    size_t n = 0;
    char *msg = ws_read_text(&t, &op, &n);
    assert(msg && op == 1 && n == 100000 && msg[0] == 'A' && msg[99999] == (char)('A' + 99999 % 26));
    free(msg);
    pthread_join(th, NULL);
    check_slow_write(sctx, cctx, slow_server, 0);
    check_slow_write(sctx, cctx, stalled_server, -1);
    check_duplex(sctx, cctx);
    check_dial_race();
    check_bg_wait(sctx, cctx);
    puts("test_ws_tls: OK");
    return 0;
}
