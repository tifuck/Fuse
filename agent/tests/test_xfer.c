/* write_binary: links the connector modules (minus main); does not start a
 * connector. Every call goes through handle_job, as the session's would. */
#include "../src/agent.h"
#include "../src/files.h"
#include "../src/jobs.h"
#include "../src/outq.h"
#include "../src/reconnect.h"
#include "../src/xfer.h"
#include <assert.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#include <openssl/evp.h>

static char dir[] = "/tmp/fuse-xfer-XXXXXX";

static int end_during_write;
ssize_t __real_pwrite64(int fd, const void *buf, size_t len, off_t offset);
ssize_t __wrap_pwrite64(int fd, const void *buf, size_t len, off_t offset) {
    if (end_during_write) {
        end_during_write = 0;
        xfer_abort_all(); /* simulates teardown while the worker holds the slot */
    }
    return __real_pwrite64(fd, buf, len, offset);
}

static void abort_all_hook(void) {
    xfer_abort_all();
}

static pthread_barrier_t opening, cleaning;
static pthread_t session_thread;

static void slow_cleanup(void) {
    assert(!pthread_equal(pthread_self(), session_thread));
    pthread_barrier_wait(&cleaning);
    pthread_barrier_wait(&cleaning);
}

/* Hold the open worker between temp creation and registration until the
 * last session frees the full queue. Only that worker can clean up. */
static void stop_during_open(void) {
    pthread_mutex_lock(&g_out_mu);
    pthread_barrier_wait(&opening);
    while (g_out_n == OUT_QMAX) pthread_cond_wait(&g_out_space, &g_out_mu);
    pthread_mutex_unlock(&g_out_mu);
}

static cJSON *job_msg(const char *jid, const char *action, const char *tid, const char *fields) {
    char *buf = malloc(strlen(fields) + 256);
    sprintf(buf, "{\"id\":\"%s\",\"op\":\"write_binary\",\"action\":\"%s\",\"transfer\":\"%s\"%s%s}", jid, action,
            tid, fields[0] ? "," : "", fields);
    cJSON *msg = cJSON_Parse(buf);
    free(buf);
    assert(msg);
    return msg;
}

/* Takes job jid's result frame out of the queue: jobs on other threads
 * may have queued theirs meanwhile. */
static cJSON *take(const char *jid) {
    pthread_mutex_lock(&g_out_mu);
    for (int k = 0; k < g_out_n; k++) {
        int i = (g_out_head + k) % OUT_QMAX;
        cJSON *r = cJSON_ParseWithLength((char *)g_outq[i].data, g_outq[i].n);
        assert(r);
        if (strcmp(json_cstr(r, "id", ""), jid) != 0) {
            cJSON_Delete(r);
            continue;
        }
        free(g_outq[i].data);
        for (; k + 1 < g_out_n; k++)
            g_outq[(g_out_head + k) % OUT_QMAX] = g_outq[(g_out_head + k + 1) % OUT_QMAX];
        g_out_tail = (g_out_tail + OUT_QMAX - 1) % OUT_QMAX;
        g_outq[g_out_tail].data = NULL;
        g_out_n--;
        pthread_mutex_unlock(&g_out_mu);
        return r;
    }
    pthread_mutex_unlock(&g_out_mu);
    fprintf(stderr, "no result for %s\n", jid);
    assert(0);
    return NULL;
}

/* The result frame of one write_binary job; its "out" parsed into *out. */
static cJSON *call(const char *action, const char *tid, const char *fields, cJSON **out) {
    cJSON *msg = job_msg("x", action, tid, fields);
    handle_job(NULL, msg);
    cJSON_Delete(msg);
    cJSON *r = take("x");
    if (out) *out = json_bool(r, "ok") ? cJSON_Parse(json_cstr(r, "out", "")) : NULL;
    return r;
}

static void expect_error(const char *action, const char *tid, const char *fields, const char *error) {
    cJSON *r = call(action, tid, fields, NULL);
    if (json_bool(r, "ok") || strcmp(json_cstr(r, "error", ""), error) != 0) {
        fprintf(stderr, "%s %s: got %s, want %s\n", action, fields, json_cstr(r, "error", "(ok)"), error);
        assert(0);
    }
    cJSON_Delete(r);
}

static cJSON *expect_ok(const char *action, const char *tid, const char *fields) {
    cJSON *out = NULL;
    cJSON *r = call(action, tid, fields, &out);
    if (!json_bool(r, "ok") || !out || !json_bool(out, "ok")) {
        fprintf(stderr, "%s %s: %s\n", action, fields, json_cstr(r, "error", "bad out"));
        assert(0);
    }
    cJSON_Delete(r);
    return out;
}

static void open_file(const char *tid, const char *name, long long size) {
    char f[PATH_MAX + 64];
    snprintf(f, sizeof(f), "\"path\":\"%s/%s\",\"size\":%lld", dir, name, size);
    cJSON_Delete(expect_ok("open", tid, f));
}

static char *chunk_fields(long long offset, const unsigned char *data, size_t n) {
    char *f = malloc(4 * ((n + 2) / 3) + 64);
    int k = sprintf(f, "\"offset\":%lld,\"data\":\"", offset);
    k += EVP_EncodeBlock((unsigned char *)f + k, data, (int)n);
    strcpy(f + k, "\"");
    return f;
}

static long long chunk(const char *tid, long long offset, const unsigned char *data, size_t n) {
    char *f = chunk_fields(offset, data, n);
    cJSON *out = expect_ok("chunk", tid, f);
    free(f);
    long long written = (long long)cJSON_GetObjectItem(out, "written")->valuedouble;
    cJSON_Delete(out);
    return written;
}

/* A chunk job on its own thread, as a session worker runs it. */
struct worker {
    pthread_t th;
    const char *id;
    cJSON *msg;
};

static void *work(void *p) {
    handle_job(NULL, ((struct worker *)p)->msg);
    return NULL;
}

static void start_chunk(struct worker *w, const char *jid, const char *tid, long long offset,
                        const unsigned char *data, size_t n) {
    char *f = chunk_fields(offset, data, n);
    w->id = jid;
    w->msg = job_msg(jid, "chunk", tid, f);
    free(f);
    assert(pthread_create(&w->th, NULL, work, w) == 0);
}

/* Waits for it to end: its result frame. */
static cJSON *finish(struct worker *w) {
    pthread_join(w->th, NULL);
    cJSON_Delete(w->msg);
    return take(w->id);
}

static int part_exists(const char *tid) {
    char p[PATH_MAX];
    snprintf(p, sizeof(p), "%s/.fuse-copy-%.16s.part", dir, tid);
    return access(p, F_OK) == 0;
}

static void read_whole(const char *name, unsigned char *buf, size_t n) {
    char p[PATH_MAX];
    snprintf(p, sizeof(p), "%s/%s", dir, name);
    int fd = open(p, O_RDONLY);
    assert(fd >= 0 && read(fd, buf, n + 1) == (ssize_t)n);
    close(fd);
}

static void sha_hex(const unsigned char *data, size_t n, char *hex) {
    unsigned char md[32];
    unsigned int len = 0;
    assert(EVP_Digest(data, n, md, &len, EVP_sha256(), NULL) == 1 && len == 32);
    for (int i = 0; i < 32; i++) sprintf(hex + 2 * i, "%02x", md[i]);
}

int main(void) {
    assert(mkdtemp(dir));
    umask(022);
    /* A chunk ahead of a gap that is never filled fails after this, not 30 s. */
    g_xfer_wait_ms = 100;
    char p[PATH_MAX], f[PATH_MAX + 128];
    static unsigned char data[70000], back[70001];
    for (size_t i = 0; i < sizeof(data); i++) data[i] = (unsigned char)(i * 7);
    const char *t1 = "0123456789abcdef0123";

    /* New file: chunks in order, sha256, 0666 minus the umask, no part file left. */
    snprintf(f, sizeof(f), "\"path\":\"%s/new\",\"size\":70000", dir);
    cJSON *out = expect_ok("open", t1, f);
    assert(!json_bool(out, "existed") && cJSON_IsNull(cJSON_GetObjectItem(out, "old_size")));
    cJSON_Delete(out);
    assert(part_exists(t1) && !agent_idle());
    expect_error("open", t1, f, "transfer already open");
    assert(chunk(t1, 0, data, 40000) == 40000);
    assert(chunk(t1, 40000, data + 40000, 30000) == 70000);
    out = expect_ok("commit", t1, "");
    char hex[65];
    sha_hex(data, sizeof(data), hex);
    assert(cJSON_GetObjectItem(out, "size")->valuedouble == 70000 && !strcmp(json_cstr(out, "sha256", ""), hex));
    cJSON_Delete(out);
    assert(!part_exists(t1) && agent_idle());
    read_whole("new", back, sizeof(data));
    assert(!memcmp(back, data, sizeof(data)));
    struct stat st, st2;
    snprintf(p, sizeof(p), "%s/new", dir);
    assert(stat(p, &st) == 0 && (st.st_mode & 0777) == 0644);
    expect_error("chunk", t1, "\"offset\":0,\"data\":\"AA==\"", "transfer not found");

    /* Replace an existing file: atomic (a new inode), keeps its mode, and the
     * caller's sha256 is checked. */
    snprintf(p, sizeof(p), "%s/old", dir);
    int fd = open(p, O_CREAT | O_WRONLY, 0640);
    assert(fd >= 0 && write(fd, "old", 3) == 3);
    close(fd);
    assert(chmod(p, 0640) == 0 && stat(p, &st) == 0);
    snprintf(f, sizeof(f), "\"path\":\"%s/old\",\"size\":5", dir);
    out = expect_ok("open", t1, f);
    assert(json_bool(out, "existed") && cJSON_GetObjectItem(out, "old_size")->valuedouble == 3);
    cJSON_Delete(out);
    assert(chunk(t1, 0, (const unsigned char *)"hello", 5) == 5);
    sha_hex((const unsigned char *)"hello", 5, hex);
    snprintf(f, sizeof(f), "\"sha256\":\"%s\"", hex);
    cJSON_Delete(expect_ok("commit", t1, f));
    read_whole("old", back, 5);
    assert(!memcmp(back, "hello", 5));
    assert(stat(p, &st2) == 0 && (st2.st_mode & 0777) == 0640 && st2.st_ino != st.st_ino);

    /* A correct digest of incoming bytes must not publish an altered part. */
    for (int cut = 0; cut < 2; cut++) {
        open_file(t1, "old", 5);
        assert(chunk(t1, 0, (const unsigned char *)"hello", 5) == 5);
        char part[PATH_MAX];
        snprintf(part, sizeof(part), "%s/.fuse-copy-%.16s.part", dir, t1);
        int alter = open(part, O_WRONLY);
        assert(alter >= 0);
        if (cut) assert(ftruncate(alter, 2) == 0);
        else assert(write(alter, "x", 1) == 1);
        close(alter);
        expect_error("commit", t1, f, cut ? "size mismatch: staged file changed" :
                     "sha256 mismatch: the written file does not match the source");
        assert(!part_exists(t1));
        read_whole("old", back, 5);
        assert(!memcmp(back, "hello", 5));
    }

    /* A sha256 mismatch: the temp goes, the target is untouched. */
    snprintf(f, sizeof(f), "\"path\":\"%s/old\",\"size\":3", dir);
    cJSON_Delete(expect_ok("open", t1, f));
    assert(chunk(t1, 0, (const unsigned char *)"abc", 3) == 3);
    snprintf(f, sizeof(f), "\"sha256\":\"%s\"", hex);
    expect_error("commit", t1, f, "sha256 mismatch: the written file does not match the source");
    assert(!part_exists(t1));
    read_whole("old", back, 5);
    assert(!memcmp(back, "hello", 5));

    /* Out of order (ahead of a gap never filled, behind, past the window),
     * oversized, size mismatch at commit (which drops it). */
    open_file(t1, "short", 10);
    expect_error("chunk", t1, "\"offset\":5,\"data\":\"AA==\"", "out of order chunk: expected offset 0");
    assert(chunk(t1, 0, data, 4) == 4);
    expect_error("chunk", t1, "\"offset\":0,\"data\":\"AA==\"", "out of order chunk: expected offset 4");
    g_xfer_wait_ms = 60000;
    int64_t t0 = now_mono_ms();
    snprintf(f, sizeof(f), "\"offset\":%d,\"data\":\"AA==\"", XFER_WINDOW + 4);
    expect_error("chunk", t1, f, "out of order chunk: expected offset 4");
    assert(now_mono_ms() - t0 < 10000);
    g_xfer_wait_ms = 100;
    char *big = chunk_fields(4, data, 7);
    expect_error("chunk", t1, big, "chunk exceeds declared size");
    free(big);
    expect_error("chunk", t1, "\"offset\":4,\"data\":\"A=AA\"", "invalid chunk data");
    expect_error("chunk", t1, "\"offset\":4,\"data\":\"\"", "invalid chunk data");
    expect_error("chunk", t1, "\"offset\":4.5,\"data\":\"AA==\"", "invalid chunk offset");
    assert(part_exists(t1));
    expect_error("commit", t1, "", "size mismatch: wrote 4 of 10");
    assert(!part_exists(t1));
    snprintf(p, sizeof(p), "%s/short", dir);
    assert(access(p, F_OK) != 0);

    /* A chunk over 512 KiB decoded is refused; exactly 512 KiB is not. */
    static unsigned char huge[XFER_CHUNK_MAX + 3];
    open_file(t1, "huge", XFER_CHUNK_MAX + 3);
    big = chunk_fields(0, huge, sizeof(huge));
    expect_error("chunk", t1, big, "invalid chunk data");
    free(big);
    assert(chunk(t1, 0, huge, XFER_CHUNK_MAX) == XFER_CHUNK_MAX);

    /* Abort unlinks; again (or unknown) is still ok. */
    cJSON_Delete(expect_ok("abort", t1, ""));
    assert(!part_exists(t1));
    cJSON_Delete(expect_ok("abort", t1, ""));
    snprintf(p, sizeof(p), "%s/huge", dir);
    assert(access(p, F_OK) != 0);

    /* Targets and parents refused at open; the size and id validated. */
    snprintf(p, sizeof(p), "%s/sub", dir);
    assert(mkdir(p, 0700) == 0);
    snprintf(f, sizeof(f), "\"path\":\"%s/sub\",\"size\":1", dir);
    expect_error("open", t1, f, "is a directory");
    snprintf(p, sizeof(p), "%s/link", dir);
    assert(symlink("new", p) == 0);
    snprintf(f, sizeof(f), "\"path\":\"%s/link\",\"size\":1", dir);
    expect_error("open", t1, f, "write target must be a regular file");
    snprintf(f, sizeof(f), "\"path\":\"%s/missing/file\",\"size\":1", dir);
    expect_error("open", t1, f, "parent directory does not exist");
    snprintf(f, sizeof(f), "\"path\":\"%s/x\",\"size\":2147483649", dir);
    expect_error("open", t1, f, "invalid size");
    snprintf(f, sizeof(f), "\"path\":\"%s/x\",\"size\":1.5", dir);
    expect_error("open", t1, f, "invalid size");
    snprintf(f, sizeof(f), "\"path\":\"%s/x\"", dir);
    expect_error("open", t1, f, "invalid size");
    expect_error("open", "0123456789ABCDEF", "", "invalid transfer id");
    expect_error("open", "0123456789abcde", "", "invalid transfer id");
    expect_error("frob", t1, "", "unknown write_binary action");
    assert(!part_exists(t1));
    open_file(t1, "x", 2147483648LL);
    cJSON_Delete(expect_ok("abort", t1, ""));

    /* At most 16 open transfers. */
    char ids[XFER_MAX + 1][24];
    for (int i = 0; i <= XFER_MAX; i++) {
        snprintf(ids[i], sizeof(ids[i]), "%016x", i + 0x100);
        if (i < XFER_MAX) open_file(ids[i], ids[i], 1);
    }
    snprintf(f, sizeof(f), "\"path\":\"%s/over\",\"size\":1", dir);
    expect_error("open", ids[XFER_MAX], f, "too many open transfers");
    /* A session end drops them all. */
    xfer_abort_all();
    for (int i = 0; i < XFER_MAX; i++) assert(!part_exists(ids[i]));

    open_file(t1, "interrupted", 1);
    end_during_write = 1;
    expect_error("chunk", t1, "\"offset\":0,\"data\":\"AA==\"", "transfer not found");
    assert(!end_during_write && !part_exists(t1) && agent_idle());

    /* The idle reaper: a busy-free transfer past the timeout goes. */
    open_file(t1, "idle", 1);
    xfer_reap(now_mono_ms());
    assert(part_exists(t1));
    int64_t saved = g_xfer_idle_ms;
    g_xfer_idle_ms = 0;
    xfer_reap(now_mono_ms() + 1);
    g_xfer_idle_ms = saved;
    xfer_wait_cleanup();
    assert(!part_exists(t1));
    expect_error("chunk", t1, "\"offset\":0,\"data\":\"AA==\"", "transfer not found");

    /* Disconnect and idle retirement reserve the slot until slow cleanup
     * finishes. No later generation may commit or delete a replacement. */
    session_thread = pthread_self();
    assert(!pthread_barrier_init(&cleaning, NULL, 2));
    g_xfer_drop_hook = slow_cleanup;
    for (int idle = 0; idle <= 1; idle++) {
        open_file(t1, "delayed", 0);
        uint64_t gen = xfer_generation();
        if (idle) xfer_reap(now_mono_ms() + g_xfer_idle_ms + 1);
        else xfer_disconnect();
        pthread_barrier_wait(&cleaning);
        assert(xfer_busy() && xfer_generation() == gen + !idle);
        expect_error("commit", t1, "", "transfer not found");
        xfer_disconnect();
        snprintf(p, sizeof(p), "%s/.fuse-copy-%.16s.part", dir, t1);
        assert(!unlink(p));
        fd = open(p, O_CREAT | O_EXCL | O_WRONLY, 0600);
        assert(fd >= 0 && !close(fd));
        pthread_barrier_wait(&cleaning);
        xfer_wait_cleanup();
        assert(!xfer_busy() && part_exists(t1));
        assert(!unlink(p));
    }
    g_xfer_drop_hook = NULL;
    pthread_barrier_destroy(&cleaning);

    /* Zero bytes: no chunk, the sha256 of empty input, an empty file. */
    open_file(t1, "zero", 0);
    sha_hex((const unsigned char *)"", 0, hex);
    snprintf(f, sizeof(f), "\"sha256\":\"%s\"", hex);
    cJSON_Delete(expect_ok("commit", t1, f));
    snprintf(p, sizeof(p), "%s/zero", dir);
    assert(lstat(p, &st) == 0 && S_ISREG(st.st_mode) && st.st_size == 0 && !part_exists(t1));

    /* The target swapped for a symlink or a directory after open: commit
     * refuses, leaves it as it is and removes the temp. */
    char dest[16];
    snprintf(p, sizeof(p), "%s/swap", dir);
    open_file(t1, "swap", 1);
    assert(chunk(t1, 0, data, 1) == 1);
    assert(symlink("zero", p) == 0);
    expect_error("commit", t1, "", "write target must be a regular file");
    assert(!part_exists(t1) && readlink(p, dest, sizeof(dest)) == 4 && !memcmp(dest, "zero", 4));
    assert(unlink(p) == 0);
    open_file(t1, "swap", 1);
    assert(chunk(t1, 0, data, 1) == 1);
    assert(mkdir(p, 0700) == 0);
    expect_error("commit", t1, "", "is a directory");
    assert(!part_exists(t1) && lstat(p, &st) == 0 && S_ISDIR(st.st_mode));
    assert(rmdir(p) == 0);

    /* Two transfers to one target: separate temps, the last commit wins. */
    const char *t2 = "fedcba9876543210fedc";
    open_file(t1, "same", 3);
    open_file(t2, "same", 3);
    assert(part_exists(t1) && part_exists(t2));
    assert(chunk(t2, 0, (const unsigned char *)"two", 3) == 3);
    assert(chunk(t1, 0, (const unsigned char *)"one", 3) == 3);
    cJSON_Delete(expect_ok("commit", t2, ""));
    read_whole("same", back, 3);
    assert(!memcmp(back, "two", 3) && part_exists(t1));
    cJSON_Delete(expect_ok("commit", t1, ""));
    read_whole("same", back, 3);
    assert(!memcmp(back, "one", 3) && !part_exists(t1) && !part_exists(t2));

    /* Chunks a little ahead wait for the ones before them: sent last to
     * first, each on its own worker, they land in order and the sha256 holds. */
    struct worker w[4];
    const char *wid[4] = {"w0", "w1", "w2", "w3"};
    g_xfer_wait_ms = 60000;
    open_file(t1, "ahead", sizeof(data));
    for (int i = 3; i >= 1; i--) start_chunk(&w[i], wid[i], t1, i * 17500LL, data + i * 17500, 17500);
    usleep(50000); /* time to reach the wait */
    assert(chunk(t1, 0, data, 17500) == 17500);
    for (int i = 1; i < 4; i++) {
        cJSON *r = finish(&w[i]);
        assert(json_bool(r, "ok"));
        cJSON_Delete(r);
    }
    sha_hex(data, sizeof(data), hex);
    snprintf(f, sizeof(f), "\"sha256\":\"%s\"", hex);
    cJSON_Delete(expect_ok("commit", t1, f));
    read_whole("ahead", back, sizeof(data));
    assert(!memcmp(back, data, sizeof(data)));

    /* An abort, or a session end, wakes a chunk waiting on a gap at once. */
    for (int end = 0; end < 2; end++) {
        open_file(t1, "wake", 10);
        start_chunk(&w[0], wid[0], t1, 5, data, 1);
        usleep(50000);
        t0 = now_mono_ms();
        if (end) xfer_abort_all();
        else cJSON_Delete(expect_ok("abort", t1, ""));
        cJSON *r = finish(&w[0]);
        assert(!json_bool(r, "ok") && !strcmp(json_cstr(r, "error", ""), "transfer not found"));
        assert(now_mono_ms() - t0 < 10000 && !part_exists(t1));
        cJSON_Delete(r);
    }
    g_xfer_wait_ms = 100;

    /* Intake reserves the job before a worker runs it. Teardown in that gap
     * must not leave a new part file or affect a reused transfer id. */
    snprintf(f, sizeof(f), "\"path\":\"%s/queued\",\"size\":1", dir);
    assert(job_admit("x"));
    xfer_abort_all();
    expect_error("open", t1, f, "session ended");
    assert(!part_exists(t1) && agent_idle());
    assert(job_admit("x"));
    xfer_abort_all();
    cJSON *fresh = job_msg("fresh", "open", t1, f);
    handle_job(NULL, fresh);
    cJSON_Delete(fresh);
    cJSON *opened = take("fresh");
    assert(json_bool(opened, "ok"));
    cJSON_Delete(opened);
    expect_error("abort", t1, "", "session ended");
    assert(part_exists(t1));
    cJSON_Delete(expect_ok("abort", t1, ""));

    /* A session end between open's start and its insert: refused, no temp. */
    g_xfer_open_hook = abort_all_hook;
    snprintf(f, sizeof(f), "\"path\":\"%s/late\",\"size\":1", dir);
    expect_error("open", t1, f, "session ended");
    g_xfer_open_hook = NULL;
    assert(!part_exists(t1));
    open_file(t1, "late", 1);
    cJSON_Delete(expect_ok("abort", t1, ""));

    for (int i = 0; i < OUT_QMAX; i++) assert(send_chunk("job", "out", "x", 1) == 0);
    assert(!pthread_barrier_init(&opening, NULL, 2));
    g_xfer_open_hook = stop_during_open;
    assert(job_admit("final"));
    enqueue_job(NULL, job_msg("final", "open", t1, f));
    pthread_barrier_wait(&opening);
    assert(part_exists(t1));
    jobs_shutdown();
    assert(!part_exists(t1) && agent_idle() && !job_admit("late"));
    pthread_barrier_destroy(&opening);

    unlink(p);
    const char *names[] = {"new", "old", "link", "zero", "same", "ahead"};
    for (int i = 0; i < 6; i++) {
        snprintf(p, sizeof(p), "%s/%s", dir, names[i]);
        unlink(p);
    }
    snprintf(p, sizeof(p), "%s/sub", dir);
    rmdir(p);
    assert(rmdir(dir) == 0);
    return 0;
}
