#ifndef FUSE_NET_H
#define FUSE_NET_H

/* Outbound TLS + WebSocket transport: URL parsing, connect, framing. */

#include <sys/socket.h>

#include <openssl/ssl.h>

struct url {
    char host[256];
    char path[256];
    int port;
};
struct tls {
    int fd;
    SSL *ssl;
    char sess_key[320]; /* host:port, or an http op's host, address and port: for TLS session resumption */
    /* Bytes read past the end of the HTTP handshake header, stashed so the
     * first WebSocket frame is not lost if the server pipelined them. */
    unsigned char pb[512];
    size_t pb_len;
    size_t pb_off;
    int bg;     /* opened by tls_connect_bg */
    int pinned; /* opened by tls_connect_ip: its session goes to the http op cache */
};

/* Header and mask bytes before a client frame's payload, at most. */
#define WS_HDR_MAX 14

int parse_url(const char *raw, struct url *u);
void url_host_header(const struct url *u, char *out, size_t cap);
int url_join_path(struct url *u, const char *suffix);
int tls_connect(struct tls *t, const struct url *u);
/* tls_connect for a thread other than the session loop (the self-update
 * fetch): its waits poll the socket alone, never the session's wake and stop
 * pipes, and give up once the agent is stopping. tls_write_all and
 * tls_read_some on it do the same. */
int tls_connect_bg(struct tls *t, const struct url *u);
void tls_close(struct tls *t);

/* The http op's pinned one-shot connection, for worker threads: connect to
 * exactly sa (no DNS) while SNI and certificate verification use host. One
 * deadline (now_mono_ms based) spans connect, handshake, write and read; the
 * job's cancel flag is noticed within 250 ms. Resumes a session the server
 * offered on an earlier op to the same host, address and port, never the
 * session loop's. Negative results: */
enum { TLS_EOF = 0, TLS_FAIL = -1, TLS_TIMEOUT = -2, TLS_CANCELLED = -3, TLS_HANDSHAKE = -4, TLS_PROXY = -5 };
/* A SOCKS5 proxy (RFC 1928) the pinned connection goes through: connect to
 * sa, then CONNECT to the pinned address, never a name. A non-empty user
 * logs in with RFC 1929 user/password (each at most 255 bytes). Any failure
 * reaching or talking to it is TLS_PROXY. */
struct socks {
    const struct sockaddr *sa;
    socklen_t len;
    const char *user, *pass;
};
struct job;
int tls_connect_ip(struct tls *t, const char *host, const struct sockaddr *sa, socklen_t len,
                   const struct socks *proxy, int64_t deadline, struct job *job);
int tls_write_job(struct tls *t, const void *buf, size_t n, int64_t deadline, struct job *job);
/* Bytes read (> 0), TLS_EOF, or a negative result above. */
int tls_read_job(struct tls *t, void *buf, size_t n, int64_t deadline, struct job *job);
int tls_write_all(struct tls *t, const void *buf, size_t n);
int tls_read_some(struct tls *t, void *buf, size_t n);
int b64(const unsigned char *in, int inlen, char *out, int outcap);
size_t ws_header(int opcode, const unsigned char *mask, size_t n, unsigned char *hdr);
/* One masked frame, header and payload, into out (n + WS_HDR_MAX bytes of
 * room). Returns its length, or 0 when no mask could be drawn. */
size_t ws_frame(int opcode, const unsigned char *data, size_t n, unsigned char *out);
int ws_handshake(struct tls *t, const struct url *u);
int ws_send(struct tls *t, int opcode, const unsigned char *data, size_t n);
int ws_send_text(struct tls *t, const char *s);
char *ws_read_text(struct tls *t, int *opcode_out, size_t *n_out);

#endif
