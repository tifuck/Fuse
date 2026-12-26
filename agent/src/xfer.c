/* Fuse connector: write_binary, a file streamed in chunks. Each transfer
 * writes .fuse-copy-<id>.part in its pinned parent directory and renames it
 * over the target on commit; abort, the idle reaper and a session end
 * unlink it, so no part file outlives its transfer. */
#include <fcntl.h>
#include <inttypes.h>
#include <pthread.h>
#include <sys/stat.h>
#include <sys/types.h>

#include <openssl/evp.h>

#include "agent.h"
#include "edit.h"
#include "files.h"
#include "outq.h"
#include "reconnect.h"
#include "xfer.h"

int64_t g_xfer_idle_ms = 300000;
int64_t g_xfer_wait_ms = 30000;
void (*g_xfer_open_hook)(void);
void (*g_xfer_drop_hook)(void);

/* used and id change under g_xfer_mu, with the slot's mu held when the
 * transfer is dropped; everything else belongs to the holder of mu. Lock
 * order: a slot's mu, then g_xfer_mu. */
enum { XFER_OPEN = 1, XFER_REAPING };
struct xfer {
    pthread_mutex_t mu;
    pthread_cond_t moved; /* written advanced, or the transfer was dropped */
    int used;
    uint64_t gen;
    char id[65];
    int fd, dfd;
    char tmp[64];
    char base[NAME_MAX + 1];
    int64_t size, written, last_ms;
    EVP_MD_CTX *sha;
    int existed;
    struct stat old;
    dev_t part_dev;
    ino_t part_ino;
};

static pthread_mutex_t g_xfer_mu = PTHREAD_MUTEX_INITIALIZER;
/* Bumped under g_xfer_mu by each session end: an open admitted before
 * one must not add its transfer after it, even if still queued. */
static uint64_t g_xfer_gen;
static struct xfer g_xfers[XFER_MAX];
static pthread_once_t g_xfer_once = PTHREAD_ONCE_INIT;
static pthread_cond_t g_reaped = PTHREAD_COND_INITIALIZER;
static int g_reaper;

uint64_t xfer_generation(void) {
    pthread_mutex_lock(&g_xfer_mu);
    uint64_t gen = g_xfer_gen;
    pthread_mutex_unlock(&g_xfer_mu);
    return gen;
}

static void xfer_init(void) {
    for (int i = 0; i < XFER_MAX; i++) {
        pthread_mutex_init(&g_xfers[i].mu, NULL);
        pthread_cond_init(&g_xfers[i].moved, NULL);
    }
}

static int fail(char *why, size_t cap, const char *msg) {
    snprintf(why, cap, "%s", msg);
    return -1;
}

static int valid_transfer(const char *t) {
    size_t n = strlen(t);
    if (n < 16 || n > 64) return 0;
    for (size_t i = 0; i < n; i++)
        if (!((t[i] >= '0' && t[i] <= '9') || (t[i] >= 'a' && t[i] <= 'f'))) return 0;
    return 1;
}

/* The open transfer named id with its mu held, or NULL. */
static void xfer_drop(struct xfer *x, int unlink_tmp);

static struct xfer *xfer_lock(const char *id, uint64_t gen) {
    for (int i = 0; i < XFER_MAX; i++) {
        struct xfer *x = &g_xfers[i];
        pthread_mutex_lock(&g_xfer_mu);
        int hit = x->used == XFER_OPEN && x->gen == gen && gen == g_xfer_gen && strcmp(x->id, id) == 0;
        pthread_mutex_unlock(&g_xfer_mu);
        if (!hit) continue;
        pthread_mutex_lock(&x->mu);
        pthread_mutex_lock(&g_xfer_mu);
        hit = x->used == XFER_OPEN && x->gen == gen && gen == g_xfer_gen && strcmp(x->id, id) == 0;
        int ended = x->used == XFER_OPEN && x->gen != g_xfer_gen;
        if (!hit && !ended) pthread_mutex_unlock(&x->mu);
        pthread_mutex_unlock(&g_xfer_mu);
        if (hit) return x;
        if (ended) xfer_drop(x, 1);
    }
    return NULL;
}

/* Takes ownership of x->mu. Release it before making the slot available
 * so the next disconnect cannot mistake a new transfer for a busy one. */
static void xfer_drop(struct xfer *x, int unlink_tmp) {
    if (x->fd >= 0) close(x->fd);
    /* A deferred drop may find an unrelated file at the part name. */
    struct stat current;
    if (unlink_tmp && fstatat(x->dfd, x->tmp, &current, AT_SYMLINK_NOFOLLOW) == 0 &&
        current.st_dev == x->part_dev && current.st_ino == x->part_ino)
        unlinkat(x->dfd, x->tmp, 0);
    close(x->dfd);
    EVP_MD_CTX_free(x->sha);
    x->fd = x->dfd = -1;
    x->sha = NULL;
    pthread_mutex_lock(&g_xfer_mu);
    x->used = 0;
    x->id[0] = 0;
    pthread_cond_broadcast(&x->moved);
    pthread_mutex_unlock(&x->mu);
    pthread_mutex_unlock(&g_xfer_mu);
}

/* Caller holds g_xfer_mu: -1 when id is already open, else the open count. */
static int xfer_count_locked(const char *id) {
    int n = 0;
    for (int i = 0; i < XFER_MAX; i++) {
        if (!g_xfers[i].used) continue;
        if (id && strcmp(g_xfers[i].id, id) == 0) return -1;
        n++;
    }
    return n;
}

int xfer_busy(void) {
    pthread_mutex_lock(&g_xfer_mu);
    int busy = xfer_count_locked(NULL) != 0;
    pthread_mutex_unlock(&g_xfer_mu);
    return busy;
}

static int target_error(const struct stat *st, char *why, size_t cap) {
    if (S_ISDIR(st->st_mode)) return fail(why, cap, "is a directory");
    if (!S_ISREG(st->st_mode)) return fail(why, cap, "write target must be a regular file");
    return 0;
}

static int xfer_open(cJSON *msg, const char *tid, uint64_t gen, cJSON *res, char *why, size_t cap) {
    int64_t size;
    if (json_int64(msg, "size", 0, BINARY_FILE_MAX, &size) != 1) return fail(why, cap, "invalid size");
    char path[PATH_MAX], dir[PATH_MAX];
    if (expand_home(json_cstr(msg, "path", ""), path, sizeof(path)) != 0) return fail(why, cap, strerror(ENAMETOOLONG));
    const char *slash = strrchr(path, '/');
    const char *base = slash ? slash + 1 : path;
    if (!base[0]) return fail(why, cap, "is a directory");
    if (strlen(base) > NAME_MAX) return fail(why, cap, strerror(ENAMETOOLONG));
    if (slash) {
        size_t n = (size_t)(slash - path);
        memcpy(dir, path, n);
        dir[n] = 0;
        if (n == 0) strcpy(dir, "/");
    } else {
        strcpy(dir, ".");
    }
    pthread_once(&g_xfer_once, xfer_init);
    pthread_mutex_lock(&g_xfer_mu);
    int open_n = xfer_count_locked(tid);
    pthread_mutex_unlock(&g_xfer_mu);
    if (open_n < 0) return fail(why, cap, "transfer already open");
    if (open_n >= XFER_MAX) return fail(why, cap, "too many open transfers");
    /* The check, the temp file and the rename all go through this one open
     * of the parent, as write_file_atomic does. */
    int dfd = open(dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dfd < 0)
        return fail(why, cap, errno == ENOENT || errno == ENOTDIR ? "parent directory does not exist" : strerror(errno));
    struct stat st;
    int existed = 0;
    if (fstatat(dfd, base, &st, AT_SYMLINK_NOFOLLOW) == 0) {
        if (target_error(&st, why, cap) != 0) {
            close(dfd);
            return -1;
        }
        existed = 1;
    } else if (errno != ENOENT) {
        fail(why, cap, strerror(errno));
        close(dfd);
        return -1;
    }
    char tmp[64];
    snprintf(tmp, sizeof(tmp), ".fuse-copy-%.16s.part", tid);
    int fd = openat(dfd, tmp, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        fail(why, cap, strerror(errno));
        close(dfd);
        return -1;
    }
    struct stat part;
    if (fstat(fd, &part) != 0) {
        fail(why, cap, strerror(errno));
        close(fd);
        unlinkat(dfd, tmp, 0);
        close(dfd);
        return -1;
    }
    EVP_MD_CTX *sha = EVP_MD_CTX_new();
    struct xfer *x = NULL;
    int ended = 0;
    if (g_xfer_open_hook) g_xfer_open_hook();
    if (sha && EVP_DigestInit_ex(sha, EVP_sha256(), NULL) == 1) {
        pthread_mutex_lock(&g_xfer_mu);
        ended = g_xfer_gen != gen;
        open_n = xfer_count_locked(tid);
        for (int i = 0; !ended && open_n >= 0 && open_n < XFER_MAX && i < XFER_MAX && !x; i++) {
            if (g_xfers[i].used) continue;
            x = &g_xfers[i];
            x->used = XFER_OPEN;
            x->gen = gen;
            x->part_dev = part.st_dev;
            x->part_ino = part.st_ino;
            snprintf(x->id, sizeof(x->id), "%s", tid);
            x->fd = fd;
            x->dfd = dfd;
            snprintf(x->tmp, sizeof(x->tmp), "%s", tmp);
            snprintf(x->base, sizeof(x->base), "%s", base);
            x->size = size;
            x->written = 0;
            x->last_ms = now_mono_ms();
            x->sha = sha;
            x->existed = existed;
            if (existed) x->old = st;
        }
        pthread_mutex_unlock(&g_xfer_mu);
    }
    if (!x) {
        if (!sha) fail(why, cap, strerror(ENOMEM));
        else if (ended) fail(why, cap, "session ended");
        else if (open_n < 0) fail(why, cap, "transfer already open");
        else fail(why, cap, "too many open transfers");
        EVP_MD_CTX_free(sha);
        close(fd);
        unlinkat(dfd, tmp, 0);
        close(dfd);
        return -1;
    }
    cJSON_AddBoolToObject(res, "existed", existed);
    if (existed) cJSON_AddNumberToObject(res, "old_size", (double)st.st_size);
    else cJSON_AddNullToObject(res, "old_size");
    return 0;
}

static int b64_value(char c) {
    return c >= 'A' && c <= 'Z' ? c - 'A' : c >= 'a' && c <= 'z' ? c - 'a' + 26 : c >= '0' && c <= '9' ? c - '0' + 52
         : c == '+' ? 62 : c == '/' ? 63 : -1;
}

/* Standard padded base64 into a new buffer; NULL if malformed. */
static unsigned char *b64_decode(const char *s, size_t n, size_t *out_n) {
    if (n == 0 || n % 4) return NULL;
    size_t pad = s[n - 1] == '=' ? (s[n - 2] == '=' ? 2 : 1) : 0;
    for (size_t i = 0; i < n - pad; i++)
        if (b64_value(s[i]) < 0) return NULL;
    unsigned char *buf = malloc(n / 4 * 3);
    if (!buf) return NULL;
    if (EVP_DecodeBlock(buf, (const unsigned char *)s, (int)n) < 0) {
        free(buf);
        return NULL;
    }
    *out_n = n / 4 * 3 - pad;
    return buf;
}

static int xfer_chunk(cJSON *msg, const char *tid, uint64_t gen, cJSON *res, char *why, size_t cap) {
    int64_t offset;
    if (json_int64(msg, "offset", 0, BINARY_FILE_MAX, &offset) != 1) return fail(why, cap, "invalid chunk offset");
    const char *data = json_cstr(msg, "data", "");
    size_t blen = strlen(data), len = 0;
    unsigned char *buf = blen <= XFER_B64_MAX ? b64_decode(data, blen, &len) : NULL;
    if (!buf || len < 1 || len > XFER_CHUNK_MAX) {
        free(buf);
        return fail(why, cap, "invalid chunk data");
    }
    struct xfer *x = xfer_lock(tid, gen);
    if (!x) {
        free(buf);
        return fail(why, cap, "transfer not found");
    }
    int rc = 0;
    /* Each chunk runs on its own worker and the server keeps several in
     * flight: one a little ahead waits (mu released) for those before it. */
    if (offset > x->written && offset - x->written < XFER_WINDOW) {
        struct timespec until;
        clock_gettime(CLOCK_REALTIME, &until);
        until.tv_sec += g_xfer_wait_ms / 1000;
        until.tv_nsec += (long)(g_xfer_wait_ms % 1000) * 1000000L;
        if (until.tv_nsec >= 1000000000L) {
            until.tv_sec++;
            until.tv_nsec -= 1000000000L;
        }
        int timed_out = 0;
        while (!rc && !timed_out && offset > x->written) {
            timed_out = pthread_cond_timedwait(&x->moved, &x->mu, &until) == ETIMEDOUT;
            pthread_mutex_lock(&g_xfer_mu);
            int ours = x->used == XFER_OPEN && x->gen == gen && gen == g_xfer_gen && strcmp(x->id, tid) == 0; /* aborted, reaped or the session ended */
            pthread_mutex_unlock(&g_xfer_mu);
            if (!ours) rc = fail(why, cap, "transfer not found");
        }
    }
    if (!rc && offset != x->written) {
        snprintf(why, cap, "out of order chunk: expected offset %" PRId64, x->written);
        rc = -1;
    } else if (!rc && (int64_t)len > x->size - x->written) {
        rc = fail(why, cap, "chunk exceeds declared size");
    }
    /* pwrite at the offset: after a short write fails, the retried chunk
     * lands on the same bytes. The transfer stays open for an abort. */
    for (size_t done = 0; !rc && done < len;) {
        ssize_t n = pwrite(x->fd, buf + done, len - done, (off_t)(offset + (int64_t)done));
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) rc = fail(why, cap, strerror(n < 0 ? errno : EIO));
        else done += (size_t)n;
    }
    if (!rc && EVP_DigestUpdate(x->sha, buf, len) != 1) rc = fail(why, cap, "sha256 failed");
    if (!rc) {
        x->written += (int64_t)len;
        x->last_ms = now_mono_ms();
        pthread_cond_broadcast(&x->moved);
        cJSON_AddNumberToObject(res, "written", (double)x->written);
    }
    /* Hand off under the generation lock: either the sweep can take mu,
     * or this worker owns cleanup after an in-flight write. */
    pthread_mutex_lock(&g_xfer_mu);
    int ended = x->used == XFER_OPEN && x->gen == gen && gen != g_xfer_gen && strcmp(x->id, tid) == 0;
    if (!ended) pthread_mutex_unlock(&x->mu);
    pthread_mutex_unlock(&g_xfer_mu);
    if (ended) {
        xfer_drop(x, 1);
        rc = fail(why, cap, "transfer not found");
    }
    free(buf);
    return rc;
}

/* Check the synced part, not just the bytes handed to pwrite. The stream
 * digest is also our reference for older clients that send no sha256. */
static int verify_part(struct xfer *x, const unsigned char *expected, struct stat *part, char *why, size_t cap) {
    if (fstat(x->fd, part) != 0) return fail(why, cap, strerror(errno));
    if (part->st_size != x->size) return fail(why, cap, "size mismatch: staged file changed");
    if (EVP_DigestInit_ex(x->sha, EVP_sha256(), NULL) != 1) return fail(why, cap, "sha256 failed");
    unsigned char buf[65536], actual[EVP_MAX_MD_SIZE];
    for (int64_t off = 0; off < x->size;) {
        if (x->gen != xfer_generation()) return fail(why, cap, "transfer not found");
        ssize_t n = pread(x->fd, buf, sizeof(buf), off);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return fail(why, cap, strerror(n < 0 ? errno : EIO));
        if (EVP_DigestUpdate(x->sha, buf, (size_t)n) != 1) return fail(why, cap, "sha256 failed");
        off += n;
    }
    if (EVP_DigestFinal_ex(x->sha, actual, NULL) != 1) return fail(why, cap, "sha256 failed");
    if (memcmp(expected, actual, 32) != 0) return fail(why, cap, "sha256 mismatch: the written file does not match the source");
    return 0;
}

static int xfer_commit(cJSON *msg, const char *tid, uint64_t gen, cJSON *res, char *why, size_t cap) {
    const char *want = json_cstr(msg, "sha256", NULL);
    struct xfer *x = xfer_lock(tid, gen);
    if (!x) return fail(why, cap, "transfer not found");
    unsigned char md[EVP_MAX_MD_SIZE];
    unsigned int mdlen = 0;
    char hex[2 * EVP_MAX_MD_SIZE + 1];
    struct stat st;
    mode_t mode = x->existed ? x->old.st_mode & 0777 : 0666 & ~current_umask();
    int rc = -1;
    if (x->written != x->size) {
        snprintf(why, cap, "size mismatch: wrote %" PRId64 " of %" PRId64, x->written, x->size);
        goto out;
    }
    if (EVP_DigestFinal_ex(x->sha, md, &mdlen) != 1) {
        fail(why, cap, "sha256 failed");
        goto out;
    }
    for (unsigned int i = 0; i < mdlen; i++) snprintf(hex + 2 * i, 3, "%02x", md[i]);
    if (want && strcmp(want, hex) != 0) {
        fail(why, cap, "sha256 mismatch: the written file does not match the source");
        goto out;
    }
    if (fchmod(x->fd, mode) != 0) {
        fail(why, cap, strerror(errno));
        goto out;
    }
    /* Keep the replaced file's owner where permitted (root), as
     * write_file_atomic does; an unprivileged connector cannot. */
    if (x->existed && (x->old.st_uid != geteuid() || x->old.st_gid != getegid()))
        if (fchown(x->fd, x->old.st_uid, x->old.st_gid) != 0) { /* not permitted: keep ours */ }
    if (fsync(x->fd) != 0) {
        fail(why, cap, strerror(errno));
        goto out;
    }
    struct stat part;
    if (verify_part(x, md, &part, why, cap) != 0) goto out;
    int closed = close(x->fd);
    x->fd = -1;
    if (closed != 0) {
        fail(why, cap, strerror(errno));
        goto out;
    }
    /* The target may have changed since open. */
    if (fstatat(x->dfd, x->base, &st, AT_SYMLINK_NOFOLLOW) == 0) {
        if (target_error(&st, why, cap) != 0) goto out;
    } else if (errno != ENOENT) {
        fail(why, cap, strerror(errno));
        goto out;
    }
    if (!file_version_matches_at(x->dfd, x->tmp, &part)) {
        fail(why, cap, "staged file changed during verification");
        goto out;
    }
    if (gen != xfer_generation()) {
        fail(why, cap, "transfer not found");
        goto out;
    }
    if (renameat(x->dfd, x->tmp, x->dfd, x->base) != 0) {
        fail(why, cap, strerror(errno));
        goto out;
    }
    (void)fsync(x->dfd);
    cJSON_AddNumberToObject(res, "size", (double)x->size);
    cJSON_AddStringToObject(res, "sha256", hex);
    rc = 0;
out:
    xfer_drop(x, rc != 0);
    return rc;
}

void write_binary_op(struct tls *t, const char *id, cJSON *msg, uint64_t gen) {
    pthread_once(&g_xfer_once, xfer_init);
    const char *action = json_cstr(msg, "action", "");
    const char *tid = json_cstr(msg, "transfer", "");
    char why[256] = "";
    cJSON *res = cJSON_CreateObject();
    cJSON_AddBoolToObject(res, "ok", 1);
    int rc;
    if (gen != xfer_generation()) rc = fail(why, sizeof(why), "session ended");
    else if (!valid_transfer(tid)) rc = fail(why, sizeof(why), "invalid transfer id");
    else if (strcmp(action, "open") == 0) rc = xfer_open(msg, tid, gen, res, why, sizeof(why));
    else if (strcmp(action, "chunk") == 0) rc = xfer_chunk(msg, tid, gen, res, why, sizeof(why));
    else if (strcmp(action, "commit") == 0) rc = xfer_commit(msg, tid, gen, res, why, sizeof(why));
    else if (strcmp(action, "abort") == 0) {
        /* Idempotent: an unknown transfer is already gone. */
        struct xfer *x = xfer_lock(tid, gen);
        if (x) xfer_drop(x, 1);
        rc = 0;
    } else rc = fail(why, sizeof(why), "unknown write_binary action");
    char *js = rc == 0 ? cJSON_PrintUnformatted(res) : NULL;
    cJSON_Delete(res);
    if (rc != 0) send_res(t, id, 0, 1, "", why, why);
    else if (!js) send_res(t, id, 0, 1, "", "out of memory", "out of memory");
    else send_res(t, id, 1, 0, js, "", "");
    free(js);
}

/* The slots themselves are the bounded queue. A retired slot stays busy
 * and reserves its ID until the single collector has closed and unlinked it. */
static struct xfer *next_retired(void) {
    for (int i = 0; i < XFER_MAX; i++)
        if (g_xfers[i].used == XFER_REAPING) return &g_xfers[i];
    return NULL;
}

static void *collect(void *unused) {
    (void)unused;
    pthread_mutex_lock(&g_xfer_mu);
    struct xfer *x;
    while ((x = next_retired())) {
        pthread_mutex_unlock(&g_xfer_mu);
        pthread_mutex_lock(&x->mu);
        if (g_xfer_drop_hook) g_xfer_drop_hook();
        xfer_drop(x, 1);
        pthread_mutex_lock(&g_xfer_mu);
    }
    g_reaper = 0;
    pthread_cond_broadcast(&g_reaped);
    pthread_mutex_unlock(&g_xfer_mu);
    return NULL;
}

static void xfer_sweep(int64_t now_ms, int all) {
    pthread_once(&g_xfer_once, xfer_init);
    pthread_mutex_lock(&g_xfer_mu);
    if (all) g_xfer_gen++;
    for (int i = 0; i < XFER_MAX; i++) {
        struct xfer *x = &g_xfers[i];
        /* Never wait in reverse lock order. A busy holder sees the new
         * generation and owns its drop; idle sweeps retry skipped slots. */
        if (x->used != XFER_OPEN || pthread_mutex_trylock(&x->mu) != 0) continue;
        if (x->gen != g_xfer_gen || now_ms - x->last_ms > g_xfer_idle_ms) {
            x->used = XFER_REAPING;
            pthread_cond_broadcast(&x->moved);
        }
        pthread_mutex_unlock(&x->mu);
    }
    if (!g_reaper && next_retired()) {
        pthread_t th;
        if (pthread_create(&th, NULL, collect, NULL) == 0) {
            g_reaper = 1;
            pthread_detach(th);
        } /* On resource exhaustion the next sweep retries. */
    }
    pthread_mutex_unlock(&g_xfer_mu);
}

void xfer_reap(int64_t now_ms) {
    xfer_sweep(now_ms, 0);
}

void xfer_disconnect(void) {
    xfer_sweep(0, 1);
}

void xfer_wait_cleanup(void) {
    pthread_mutex_lock(&g_xfer_mu);
    while (g_reaper) pthread_cond_wait(&g_reaped, &g_xfer_mu);
    int retry = next_retired() != NULL;
    if (retry) g_reaper = 1;
    pthread_mutex_unlock(&g_xfer_mu);
    if (retry) collect(NULL); /* thread creation failed */
}

void xfer_abort_all(void) {
    xfer_disconnect();
    xfer_wait_cleanup();
}
