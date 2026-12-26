#ifndef FUSE_XFER_H
#define FUSE_XFER_H

/* write_binary: a file streamed in chunks (the server's copy_file relays it
 * from another host), written to a temp file and renamed into place. */

#include <stdint.h>

#include "agent.h"

#define XFER_MAX 16                 /* open transfers per connector */
#define XFER_CHUNK_MAX (512 * 1024) /* decoded bytes per chunk */
#define XFER_B64_MAX 699052         /* base64 length of XFER_CHUNK_MAX */
/* A chunk up to this far ahead of what was written waits for the rest. */
#define XFER_WINDOW (4 * XFER_CHUNK_MAX)

/* A transfer idle this long is aborted. Tests lower it. */
extern int64_t g_xfer_idle_ms;
/* How long a chunk ahead waits before it fails as out of order. Tests lower it. */
extern int64_t g_xfer_wait_ms;
/* Tests only: runs in open just before the transfer is added. */
extern void (*g_xfer_open_hook)(void);
/* Tests only: pause deferred cleanup before closing the part. */
extern void (*g_xfer_drop_hook)(void);

struct tls;

uint64_t xfer_generation(void);
void write_binary_op(struct tls *t, const char *id, cJSON *msg, uint64_t gen);
/* Aborts idle transfers; never waits on one that is busy. */
void xfer_reap(int64_t now_ms);
/* Invalidate immediately; close and remove off the socket loop. */
void xfer_disconnect(void);
/* Drain deferred drops. Permanent shutdown also joins the job workers. */
void xfer_wait_cleanup(void);
void xfer_abort_all(void);
/* Open or still cleaning up a part file. */
int xfer_busy(void);

#endif
