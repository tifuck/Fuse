#include "../src/agent.h"
#include "../src/outq.h"
#include "../src/lifecycle.h"
#include "../src/net.h"
#include <assert.h>
#include <pthread.h>
#include <string.h>

static void *terminal(void *unused) {
    (void)unused;
    send_res(NULL, "done", 1, 0, "", "", "");
    return NULL;
}

/* What out_flush_with wrote, as the socket would carry it. */
static unsigned char g_wire[1 << 20];
static size_t g_wire_n, g_read;
static int g_writes, g_fail;

static int capture(void *ctx, const unsigned char *buf, size_t n) {
    (void)ctx;
    if (g_fail) return -1;
    assert(g_wire_n + n <= sizeof(g_wire));
    memcpy(g_wire + g_wire_n, buf, n);
    g_wire_n += n;
    g_writes++;
    return 0;
}

/* The next client text frame on the wire, unmasked and parsed. */
static cJSON *next_frame(void) {
    const unsigned char *h = g_wire + g_read;
    assert(g_read + 6 <= g_wire_n && h[0] == 0x81 && (h[1] & 0x80));
    size_t n = h[1] & 0x7f, hl = 2;
    if (n == 126) {
        n = (size_t)h[2] << 8 | h[3];
        hl = 4;
    } else if (n == 127) {
        n = 0;
        for (int i = 2; i < 10; i++) n = n << 8 | h[i];
        hl = 10;
    }
    assert(g_read + hl + 4 + n <= g_wire_n);
    char *p = malloc(n);
    for (size_t i = 0; i < n; i++) p[i] = (char)(h[hl + 4 + i] ^ h[hl + (i & 3)]);
    g_read += hl + 4 + n;
    cJSON *o = cJSON_ParseWithLength(p, n);
    free(p);
    assert(o);
    return o;
}

static void expect_frame(const char *t, const char *id) {
    cJSON *o = next_frame();
    assert(!strcmp(json_cstr(o, "t", ""), t) && !strcmp(json_cstr(o, "id", ""), id));
    cJSON_Delete(o);
}

int main(void) {
    /* Every byte crosses as valid JSON: a raw control byte inside the string
     * makes the server's strict parser drop the whole frame. */
    char all[255];
    for (int i = 0; i < 255; i++) all[i] = (char)(i + 1);
    assert(send_chunk("job", "out", all, sizeof(all)) == 0);
    const unsigned char *frame = g_outq[g_out_head].data;
    for (size_t i = 0; i < g_outq[g_out_head].n; i++) assert(frame[i] >= 0x20);
    cJSON *parsed = cJSON_ParseWithLength((const char *)frame, g_outq[g_out_head].n);
    const char *data = json_cstr(parsed, "data", NULL);
    /* ASCII round-trips exactly; each lone high byte (not valid UTF-8, which
     * a WebSocket text frame must be) arrives as U+FFFD. */
    assert(data && strlen(data) == 127 + 128 * 3 && !memcmp(data, all, 127));
    for (int i = 0; i < 128; i++) assert(!memcmp(data + 127 + i * 3, "\xef\xbf\xbd", 3));
    cJSON_Delete(parsed);
    free(g_outq[g_out_head].data);
    g_out_head = (g_out_head + 1) % OUT_QMAX;
    g_out_n--;

    /* Streaming exec stops reading while the queue is within the reserve. */
    assert(out_has_room());
    for (int i = 0; i < OUT_QMAX - OUT_STREAM_RESERVE; i++)
        assert(send_chunk("job", "out", "x", 1) == 0);
    assert(!out_has_room());
    for (int i = OUT_QMAX - OUT_STREAM_RESERVE; i < OUT_QMAX; i++)
        assert(send_chunk("job", "out", "x", 1) == 0);
    assert(send_chunk("job", "out", "lost", 4) == -1);
    pthread_t producer;
    assert(pthread_create(&producer, NULL, terminal, NULL) == 0);
    pthread_mutex_lock(&g_out_mu);
    free(g_outq[g_out_head].data);
    g_out_head = (g_out_head + 1) % OUT_QMAX;
    g_out_n--;
    pthread_cond_signal(&g_out_space);
    pthread_mutex_unlock(&g_out_mu);
    pthread_join(producer, NULL);
    assert(g_out_n == OUT_QMAX);
    int last = (g_out_tail + OUT_QMAX - 1) % OUT_QMAX;
    assert(memmem(g_outq[last].data, g_outq[last].n, "\"t\":\"res\"", 9));
    for (int i = 0; i < OUT_QMAX; i++) free(g_outq[i].data);
    g_out_n = g_out_head = g_out_tail = 0;

    /* Small frames go out together in one write, each its own frame. A
     * result overtakes queued output of other jobs, never its own job's:
     * stats and B's result first, A's result after A's chunks. */
    for (int i = 0; i < 4; i++) assert(send_chunk("A", "out", "a", 1) == 0);
    send_res(NULL, "A", 1, 0, "", "", "");
    const char stats[] = "{\"t\":\"stats\"}";
    assert(out_enqueue(1, (const unsigned char *)stats, sizeof(stats) - 1) == 0);
    send_res(NULL, "B", 1, 0, "", "", "");
    assert(out_flush_with(capture, NULL) == 0 && g_out_n == 0 && g_writes == 1);
    expect_frame("stats", "");
    expect_frame("res", "B");
    for (int i = 0; i < 4; i++) expect_frame("chunk", "A");
    expect_frame("res", "A");
    assert(g_read == g_wire_n);

    /* A failed write leaves every frame of it queued, whole. */
    for (int i = 0; i < 3; i++) assert(send_chunk("C", "out", "c", 1) == 0);
    g_fail = 1;
    assert(out_flush_with(capture, NULL) == -1 && g_out_n == 3);
    g_fail = 0;
    assert(out_flush_with(capture, NULL) == 0 && g_out_n == 0);
    for (int i = 0; i < 3; i++) expect_frame("chunk", "C");

    /* One pass sends about OUT_FLUSH_BUDGET bytes, so the session reads the
     * socket between passes. The result of D still waits for D's chunks. */
    static char bulk[8000];
    memset(bulk, 'd', sizeof(bulk));
    for (int i = 0; i < 20; i++) {
        bulk[0] = (char)('a' + i);
        assert(send_chunk("D", "out", bulk, sizeof(bulk)) == 0);
    }
    send_res(NULL, "D", 1, 0, "", "", "");
    send_res(NULL, "E", 1, 0, "", "", "");
    size_t before = g_wire_n;
    g_writes = 0;
    assert(out_flush_with(capture, NULL) == 0);
    assert(g_wire_n - before >= OUT_FLUSH_BUDGET - sizeof(bulk) && g_wire_n - before < OUT_FLUSH_BUDGET + sizeof(bulk));
    assert(g_writes > 1 && g_out_n > 1);
    while (g_out_n) assert(out_flush_with(capture, NULL) == 0);
    expect_frame("res", "E");
    for (int i = 0; i < 20; i++) {
        cJSON *o = next_frame();
        const char *d = json_cstr(o, "data", "");
        assert(!strcmp(json_cstr(o, "id", ""), "D") && strlen(d) == sizeof(bulk) && d[0] == 'a' + i);
        cJSON_Delete(o);
    }
    expect_frame("res", "D");

    /* A frame larger than the budget still goes, alone. */
    static char huge[OUT_FLUSH_BUDGET + 1000];
    memset(huge, 'h', sizeof(huge));
    assert(send_chunk("F", "out", huge, sizeof(huge)) == 0);
    assert(send_chunk("F", "out", "f", 1) == 0);
    g_writes = 0;
    assert(out_flush_with(capture, NULL) == 0 && g_writes == 1 && g_out_n == 1);
    assert(out_flush_with(capture, NULL) == 0 && g_out_n == 0);
    expect_frame("chunk", "F");
    expect_frame("chunk", "F");
    assert(g_read == g_wire_n);

    /* An intake refusal whose direct send fails is queued for the next
     * session instead of vanishing (the write fails at once while stopping). */
    struct tls dead;
    memset(&dead, 0, sizeof(dead));
    g_stop_main = 1;
    send_res(&dead, "busyjob", 0, 1, "", "", "agent is busy");
    g_stop_main = 0;
    assert(g_out_n == 1);
    assert(memmem(g_outq[g_out_head].data, g_outq[g_out_head].n, "agent is busy", 13));
    free(g_outq[g_out_head].data);
    return 0;
}
