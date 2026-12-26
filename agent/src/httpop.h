#ifndef FUSE_HTTPOP_H
#define FUSE_HTTPOP_H

/* The http op relays raw HTTP over pinned TLS. Only an opted-in, fully
 * framed GET exchange can leave a socket for a later job. */

#include "agent.h"
#include "jobs.h"

#define HTTP_REQ_MAX 65536
#define HTTP_CHUNK 32768
#define HTTP_MAX_BYTES (32 * 1024 * 1024)

struct tls;

void http_op(struct tls *t, const char *id, cJSON *msg, struct job *job);
/* Alongside xfer_reap in the session loop; INT64_MAX drops all idle sockets. */
void http_reap(int64_t now_ms);

#endif
