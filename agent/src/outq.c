/* Fuse connector: outbound frame queue and result/chunk envelopes. */
#include <pthread.h>
#include <time.h>

#include "agent.h"
#include "lifecycle.h"
#include "net.h"
#include "outq.h"

struct out_frame g_outq[OUT_QMAX];

int g_out_head = 0, g_out_tail = 0, g_out_n = 0;

pthread_mutex_t g_out_mu = PTHREAD_MUTEX_INITIALIZER;

pthread_cond_t g_out_space = PTHREAD_COND_INITIALIZER;
static int stopped;

void out_shutdown(void) {
    pthread_mutex_lock(&g_out_mu);
    stopped = 1;
    while (g_out_n) {
        free(g_outq[g_out_head].data);
        g_outq[g_out_head].data = NULL;
        g_out_head = (g_out_head + 1) % OUT_QMAX;
        g_out_n--;
    }
    pthread_cond_broadcast(&g_out_space);
    pthread_mutex_unlock(&g_out_mu);
}

void out_wake(void) {
    /* Pure wakeup: byte 0 carries no wake reason. */
    if (g_wake_wr >= 0) {
        char x = 0;
        (void)!write(g_wake_wr, &x, 1);
    }
}

/* Takes ownership of copy (freed on failure). id: the job of a chunk or
 * result, NULL for other frames. */
static int out_push(int opcode, unsigned char *copy, size_t n, int reliable, int chunk, const char *id) {
    pthread_mutex_lock(&g_out_mu);
    while (!stopped && reliable && g_out_n >= OUT_QMAX)
        pthread_cond_wait(&g_out_space, &g_out_mu);
    if (stopped || g_out_n >= OUT_QMAX) {
        pthread_mutex_unlock(&g_out_mu);
        free(copy);
        return -1;
    }
    g_outq[g_out_tail].opcode = opcode;
    g_outq[g_out_tail].data = copy;
    g_outq[g_out_tail].n = n;
    g_outq[g_out_tail].chunk = chunk;
    /* A clipped id can only match more chunks: the result waits, never jumps. */
    snprintf(g_outq[g_out_tail].id, sizeof(g_outq[g_out_tail].id), "%s", id ? id : "");
    g_out_tail = (g_out_tail + 1) % OUT_QMAX;
    g_out_n++;
    pthread_mutex_unlock(&g_out_mu);
    out_wake();
    return 0;
}

int out_push_text(char *s) {
    return out_push(1, (unsigned char *)s, strlen(s), 1, 0, NULL);
}

int out_enqueue(int opcode, const unsigned char *data, size_t n) {
    unsigned char *copy = malloc(n ? n : 1);
    if (!copy) return -1;
    if (n) memcpy(copy, data, n);
    return out_push(opcode, copy, n, 0, 0, NULL);
}

/* Under g_out_mu: the frame at queue offset i must wait for the chunks ahead
 * of it. Chunks keep their order; a result waits behind chunks of its own
 * job, which the server must get first. */
static int out_held(int i) {
    const struct out_frame *f = &g_outq[(g_out_head + i) % OUT_QMAX];
    if (f->chunk) return 1;
    if (!f->id[0]) return 0;
    for (int j = 0; j < i; j++) {
        const struct out_frame *c = &g_outq[(g_out_head + j) % OUT_QMAX];
        if (c->chunk && strcmp(c->id, f->id) == 0) return 1;
    }
    return 0;
}

/* Under g_out_mu: queue offsets of the next frames to send, in send order,
 * at most cap bytes but at least one frame. Frames not held first, then the
 * rest in queue order; stopping at the first that does not fit keeps both
 * orders. */
static int out_pick(int *pick, size_t cap) {
    char taken[OUT_QMAX] = {0};
    size_t bytes = 0;
    int k = 0;
    for (int pass = 0; pass < 2; pass++)
        for (int i = 0; i < g_out_n; i++) {
            if (taken[i] || (pass == 0 && out_held(i))) continue;
            size_t w = g_outq[(g_out_head + i) % OUT_QMAX].n + WS_HDR_MAX;
            if (k && bytes + w > cap) return k;
            pick[k++] = i;
            taken[i] = 1;
            bytes += w;
        }
    return k;
}

/* Under g_out_mu: drop the k picked frames, the others keep their order. */
static void out_drop(const int *pick, int k) {
    char gone[OUT_QMAX] = {0};
    int last = 0;
    for (int j = 0; j < k; j++) {
        gone[pick[j]] = 1;
        if (pick[j] > last) last = pick[j];
    }
    for (int src = last, dst = last; src >= 0; src--)
        if (!gone[src]) g_outq[(g_out_head + dst--) % OUT_QMAX] = g_outq[(g_out_head + src) % OUT_QMAX];
    for (int j = 0; j < k; j++) g_outq[(g_out_head + j) % OUT_QMAX].data = NULL;
    g_out_head = (g_out_head + k) % OUT_QMAX;
    g_out_n -= k;
}

int out_flush_with(int (*send)(void *ctx, const unsigned char *buf, size_t n), void *ctx) {
    /* Peek, send, pop only on success: a frame whose send fails mid-stream
     * stays queued and is re-sent whole on the next connection. Partial
     * bytes went to a dead socket, so the re-send cannot duplicate. Frames
     * written together fit one TLS record, which arrives whole or not at
     * all. Bounded per call so the session reads between batches. */
    static unsigned char small[OUT_COALESCE]; /* network thread only */
    for (size_t sent = 0; sent < OUT_FLUSH_BUDGET;) {
        int pick[OUT_QMAX];
        struct out_frame f[OUT_QMAX];
        size_t left = OUT_FLUSH_BUDGET - sent, total = 0, len = 0;
        pthread_mutex_lock(&g_out_mu);
        int k = out_pick(pick, left < OUT_COALESCE ? left : OUT_COALESCE);
        for (int j = 0; j < k; j++) {
            f[j] = g_outq[(g_out_head + pick[j]) % OUT_QMAX];
            total += f[j].n + WS_HDR_MAX;
        }
        pthread_mutex_unlock(&g_out_mu);
        if (!k) return 0;
        unsigned char *buf = total <= sizeof(small) ? small : malloc(total);
        if (!buf) return -1;
        int rc = 0;
        for (int j = 0; j < k && rc == 0; j++) {
            size_t w = ws_frame(f[j].opcode, f[j].data, f[j].n, buf + len);
            if (!w) rc = -1;
            len += w;
        }
        if (rc == 0) rc = send(ctx, buf, len);
        if (buf != small) free(buf);
        if (rc != 0) return -1;
        pthread_mutex_lock(&g_out_mu);
        out_drop(pick, k);
        pthread_cond_broadcast(&g_out_space); /* reliable producers and held streams */
        pthread_mutex_unlock(&g_out_mu);
        for (int j = 0; j < k; j++) free(f[j].data);
        sent += total;
    }
    return 0;
}

static int tls_write_ctx(void *ctx, const unsigned char *buf, size_t n) {
    struct tls *t = ctx;
    return t && t->ssl ? tls_write_all(t, buf, n) : -1;
}

int out_flush(struct tls *t) {
    return out_flush_with(tls_write_ctx, t);
}

int out_has_room(void) {
    pthread_mutex_lock(&g_out_mu);
    int room = g_out_n < OUT_QMAX - OUT_STREAM_RESERVE;
    pthread_mutex_unlock(&g_out_mu);
    return room;
}

void out_wait_room(int ms) {
    struct timespec until;
    clock_gettime(CLOCK_REALTIME, &until);
    until.tv_sec += ms / 1000;
    until.tv_nsec += (long)(ms % 1000) * 1000000L;
    if (until.tv_nsec >= 1000000000L) {
        until.tv_sec++;
        until.tv_nsec -= 1000000000L;
    }
    pthread_mutex_lock(&g_out_mu);
    while (g_out_n >= OUT_QMAX - OUT_STREAM_RESERVE &&
           pthread_cond_timedwait(&g_out_space, &g_out_mu, &until) == 0) {
    }
    pthread_mutex_unlock(&g_out_mu);
}

/* Written straight into the queued buffer: the cJSON tree, its print and
 * the queue copy cost three passes over every output chunk. Output is
 * arbitrary bytes, so the escaper also covers NUL and invalid UTF-8. */
int send_chunk(const char *id, const char *stream, const char *data, size_t n) {
    if (!data || !n) return 0;
    if (!id) id = "";
    if (!stream) stream = "out";
    size_t idn = strlen(id), sn = strlen(stream);
    char *buf = malloc(64 + (idn + sn + n) * 6);
    if (!buf) return -1;
    char *w = stpcpy(buf, "{\"v\":1,\"t\":\"chunk\",\"id\":\"");
    w = json_escape_into(w, id, idn);
    w = stpcpy(w, "\",\"stream\":\"");
    w = json_escape_into(w, stream, sn);
    w = stpcpy(w, "\",\"data\":\"");
    w = json_escape_into(w, data, n);
    w = stpcpy(w, "\"}");
    return out_push(1, (unsigned char *)buf, (size_t)(w - buf), 0, 1, id);
}

/* The http op's response bytes. Reliable: it waits for queue space like a
 * terminal result, since a dropped chunk would corrupt the response. */
int send_chunk_b64(const char *id, const unsigned char *data, size_t n) {
    if (!id) id = "";
    size_t idn = strlen(id), cap = 4 * ((n + 2) / 3) + 1;
    char *buf = malloc(64 + idn * 6 + cap);
    if (!buf) return -1;
    char *w = stpcpy(buf, "{\"v\":1,\"t\":\"chunk\",\"id\":\"");
    w = json_escape_into(w, id, idn);
    w = stpcpy(w, "\",\"stream\":\"b64\",\"data\":\"");
    if (b64(data, (int)n, w, (int)cap) != 0) {
        free(buf);
        return -1;
    }
    w = stpcpy(w + strlen(w), "\"}");
    return out_push(1, (unsigned char *)buf, (size_t)(w - buf), 1, 1, id);
}

void send_res_tmo_len(struct tls *t, const char *id, int ok, int exit_code,
                      const char *out, size_t out_len, const char *err, size_t err_len,
                      const char *error, int timed_out, int clipped) {
    cJSON *o = cJSON_CreateObject();
    cJSON_AddNumberToObject(o, "v", 1);
    cJSON_AddStringToObject(o, "t", "res");
    cJSON_AddStringToObject(o, "id", id ? id : "");
    cJSON_AddBoolToObject(o, "ok", ok);
    cJSON_AddNumberToObject(o, "exit", exit_code);
    cJSON_AddItemToObject(o, "out", json_string_bytes(out ? out : "", out ? out_len : 0));
    cJSON_AddItemToObject(o, "err", json_string_bytes(err ? err : "", err ? err_len : 0));
    /* Often a raw output line (a failed exec's first line): sanitized too. */
    if (error && error[0]) cJSON_AddItemToObject(o, "error", json_string_bytes(error, strlen(error)));
    if (timed_out) cJSON_AddBoolToObject(o, "timeout", 1);
    cJSON_AddBoolToObject(o, "termination_confirmed", exit_code >= 0);
    /* Reported from the operation that produced the output. Matching the
     * marker text instead would flag any file that mentions it. */
    cJSON_AddBoolToObject(o, "truncated", clipped);
     char *s = cJSON_PrintUnformatted(o);
     cJSON_Delete(o);
     if (s) {
         /* Only the network thread supplies t (intake rejection). It must
          * never wait for itself to drain the outbound queue. Workers retain
          * their slot until their terminal result has bounded queue space. */
         /* A refusal lost to a dead socket is queued (never waiting) for the
          * next session; dropped, the server would wait on a job that never ran. */
         if (!t) out_push(1, (unsigned char *)s, strlen(s), 1, 0, id);
         else if (ws_send_text(t, s) != 0) out_push(1, (unsigned char *)s, strlen(s), 0, 0, id);
         else free(s);
     }
}

void send_res_tmo(struct tls *t, const char *id, int ok, int exit_code, const char *out, const char *err, const char *error, int timed_out, int clipped) {
    send_res_tmo_len(t, id, ok, exit_code, out, out ? strlen(out) : 0,
                     err, err ? strlen(err) : 0, error, timed_out, clipped);
}

void send_res(struct tls *t, const char *id, int ok, int exit_code, const char *out, const char *err, const char *error) {
    send_res_tmo(t, id, ok, exit_code, out, err, error, 0, 0);
}
