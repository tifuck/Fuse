#ifndef FUSE_OUTQ_H
#define FUSE_OUTQ_H

/* Outbound frame queue: worker threads enqueue, the session loop drains.
 * Reliable producers (terminal results) block for space; chunks drop, so
 * streaming exec checks out_has_room() and stops reading until it is true.
 * Results and other frames go out ahead of queued chunks, except behind
 * chunks of their own job. */

/* Slots streamed output leaves free for results and other jobs' frames. */
#define OUT_STREAM_RESERVE 16
/* Bytes out_flush sends (at least one frame) before the session flushes
 * terminals and reads the socket again. */
#define OUT_FLUSH_BUDGET (64 * 1024)
/* Consecutive frames written together: one TLS record at most. */
#define OUT_COALESCE 16384

#include <pthread.h>

#include "agent.h"

struct tls;

struct out_frame {
    int opcode;
    unsigned char *data;
    size_t n;
    int chunk;   /* job output, sent after other frames */
    char id[16]; /* job id of a chunk or result, else empty */
};

extern struct out_frame g_outq[OUT_QMAX];
extern int g_out_head, g_out_tail, g_out_n;
extern pthread_mutex_t g_out_mu;
extern pthread_cond_t g_out_space;

int out_enqueue(int opcode, const unsigned char *data, size_t n);
/* A worker's terminal text frame: waits for queue space like send_res(NULL,
 * ...). Takes ownership of s. */
int out_push_text(char *s);
/* Wakes the session loop to flush. */
void out_wake(void);
void out_shutdown(void);
/* One bounded pass: up to OUT_FLUSH_BUDGET bytes of WebSocket frames, given
 * to send one buffer at a time. A frame leaves the queue only once the
 * send that holds it succeeded. */
int out_flush_with(int (*send)(void *ctx, const unsigned char *buf, size_t n), void *ctx);
int out_flush(struct tls *t);
int out_has_room(void);
/* Wait up to ms for stream room (out_has_room) to open. */
void out_wait_room(int ms);
int send_chunk(const char *id, const char *stream, const char *data, size_t n);
int send_chunk_b64(const char *id, const unsigned char *data, size_t n);
void send_res_tmo_len(struct tls *t, const char *id, int ok, int exit_code,
                      const char *out, size_t out_len, const char *err, size_t err_len,
                      const char *error, int timed_out, int clipped);
void send_res_tmo(struct tls *t, const char *id, int ok, int exit_code, const char *out,
                  const char *err, const char *error, int timed_out, int clipped);
void send_res(struct tls *t, const char *id, int ok, int exit_code, const char *out,
              const char *err, const char *error);

#endif
