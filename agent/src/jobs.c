/* Fuse connector: job registry, worker pool, intake queue and op dispatch. */
#include <errno.h>
#include <pthread.h>
#include <signal.h>
#include <sys/stat.h>
#include <time.h>
#include <sys/types.h>

#include "agent.h"
#include "edit.h"
#include "exec.h"
#include "files.h"
#include "httpop.h"
#include "jobs.h"
#include "net.h"
#include "outq.h"
#include "pty.h"
#include "xfer.h"

struct job g_jobs[MAX_JOBS];

pthread_mutex_t g_job_mu = PTHREAD_MUTEX_INITIALIZER;

static pthread_cond_t g_job_cv = PTHREAD_COND_INITIALIZER;

static cJSON *g_queue[MAX_QUEUE];

static int g_qhead = 0, g_qtail = 0;
int g_qcount = 0;

/* Workers start on demand up to MAX_JOBS: every command is an exec_stream,
 * and a fixed pool let a few long background commands queue even a quick
 * read behind them. Idle extras exit; WORKERS stay warm. */
static int g_workers = 0, g_idle = 0, g_stopping = 0;

int g_busy = 0;

static void job_init(struct job *j, const char *id) {
    memset(j, 0, sizeof(*j));
    strcpy(j->id, id); /* caller checked the length */
    j->xfer_gen = xfer_generation();
}

struct job *job_reserve(const char *id) {
    /* Reject rather than truncate: two ids sharing a 15-char prefix would
     * collide in one slot, and cancel would hit the wrong job. */
    if (!id || !id[0] || strlen(id) >= sizeof(g_jobs[0].id)) return NULL;
    pthread_mutex_lock(&g_job_mu);
    for (int i = 0; i < MAX_JOBS; i++) {
        if (g_jobs[i].id[0] && strcmp(g_jobs[i].id, id) == 0) {
            pthread_mutex_unlock(&g_job_mu);
            return &g_jobs[i];
        }
    }
    for (int i = 0; i < MAX_JOBS; i++) {
        if (!g_jobs[i].id[0]) {
            job_init(&g_jobs[i], id);
            pthread_mutex_unlock(&g_job_mu);
            return &g_jobs[i];
        }
    }
    pthread_mutex_unlock(&g_job_mu);
    return NULL;
}

/* Intake: reserve a fresh slot, refusing an id that is already live. Two jobs
 * sharing a slot would let either one's finish clear the other's pid, so
 * cancel would lose the running process. */
int job_admit(const char *id) {
    if (!id || !id[0] || strlen(id) >= sizeof(g_jobs[0].id)) return 0;
    pthread_mutex_lock(&g_job_mu);
    if (g_stopping) {
        pthread_mutex_unlock(&g_job_mu);
        return 0;
    }
    int free_slot = -1;
    for (int i = 0; i < MAX_JOBS; i++) {
        if (g_jobs[i].id[0] && strcmp(g_jobs[i].id, id) == 0) {
            pthread_mutex_unlock(&g_job_mu);
            return 0;
        }
        if (free_slot < 0 && !g_jobs[i].id[0]) free_slot = i;
    }
    if (free_slot >= 0) job_init(&g_jobs[free_slot], id);
    pthread_mutex_unlock(&g_job_mu);
    return free_slot >= 0;
}

static void job_clear(struct job *j) {
    if (!j) return;
    pthread_mutex_lock(&g_job_mu);
    memset(j, 0, sizeof(*j));
    pthread_mutex_unlock(&g_job_mu);
}

int job_cancelled(struct job *j) {
    pthread_mutex_lock(&g_job_mu);
    int cancelled = j && j->cancel;
    pthread_mutex_unlock(&g_job_mu);
    return cancelled;
}

void jobs_cancel(const char *id) {
    pthread_mutex_lock(&g_job_mu);
    for (int i = 0; i < MAX_JOBS; i++) {
        struct job *j = &g_jobs[i];
        if (!j->id[0] || (id && strcmp(j->id, id) != 0)) continue;
        j->cancel = 1;
        if (j->pid > 0) kill(-j->pid, SIGKILL);
        /* PTY workers own their own pid and send SIGHUP, then SIGKILL. */
        pty_wake(j->id);
    }
    pthread_mutex_unlock(&g_job_mu);
}

static void *job_worker(void *arg) {
    (void)arg;
    pthread_mutex_lock(&g_job_mu);
    for (;;) {
        /* g_idle already counts this worker (its spawn, or its last job). */
        while (!g_stopping && g_qcount == 0) {
            struct timespec until;
            clock_gettime(CLOCK_REALTIME, &until);
            until.tv_sec += 60;
            if (pthread_cond_timedwait(&g_job_cv, &g_job_mu, &until) == ETIMEDOUT && g_qcount == 0 &&
                g_workers > WORKERS) {
                goto finished;
            }
        }
        if (g_stopping) break;
        g_idle--;
        cJSON *o = g_queue[g_qhead];
        g_queue[g_qhead] = NULL;
        g_qhead = (g_qhead + 1) % MAX_QUEUE;
        g_qcount--;
        g_busy++;
        pthread_mutex_unlock(&g_job_mu);
        if (o) {
            handle_job(NULL, o);
            cJSON_Delete(o);
        }
        pthread_mutex_lock(&g_job_mu);
        g_busy--;
        g_idle++;
    }
finished:
    g_idle--;
    if (--g_workers == 0) pthread_cond_broadcast(&g_job_cv);
    pthread_mutex_unlock(&g_job_mu);
    return NULL;
}

/* Permanent stop only: no network thread remains to drain results. A
 * worker already publishing a file must finish its write or rollback. */
void jobs_shutdown(void) {
    pthread_mutex_lock(&g_job_mu);
    g_stopping = 1;
    while (g_qcount) {
        cJSON_Delete(g_queue[g_qhead]);
        g_queue[g_qhead] = NULL;
        g_qhead = (g_qhead + 1) % MAX_QUEUE;
        g_qcount--;
    }
    pthread_cond_broadcast(&g_job_cv);
    pthread_mutex_unlock(&g_job_mu);
    jobs_cancel(NULL);
    xfer_abort_all();
    out_shutdown();
    pthread_mutex_lock(&g_job_mu);
    while (g_workers) pthread_cond_wait(&g_job_cv, &g_job_mu);
    memset(g_jobs, 0, sizeof(g_jobs));
    pthread_mutex_unlock(&g_job_mu);
}

/* Caller holds g_job_mu: one idle worker per queued job. */
static void spawn_workers_locked(void) {
    while (g_idle < g_qcount && g_workers < MAX_JOBS) {
        pthread_t th;
        if (pthread_create(&th, NULL, job_worker, NULL) != 0) break;
        pthread_detach(th);
        g_workers++;
        g_idle++;
    }
}

/* Takes ownership of `owned` (a parsed job object); parses it exactly once. */
void enqueue_job(struct tls *t, cJSON *owned) {
    pthread_mutex_lock(&g_job_mu);
    if (g_stopping) {
        pthread_mutex_unlock(&g_job_mu);
        cJSON_Delete(owned);
        return;
    }
    if (g_qcount >= MAX_QUEUE || g_qcount + g_busy >= MAX_JOBS) {
        pthread_mutex_unlock(&g_job_mu);
        char id[16] = {0};
        if (owned) json_str(owned, "id", id, sizeof(id));
        cJSON_Delete(owned);
        job_clear(job_reserve(id));
        send_res(t, id, 0, 1, "", "", "agent is busy");
        return;
    }
    g_queue[g_qtail] = owned;
    g_qtail = (g_qtail + 1) % MAX_QUEUE;
    g_qcount++;
    spawn_workers_locked();
    pthread_cond_signal(&g_job_cv);
    pthread_mutex_unlock(&g_job_mu);
}

/* write and replace take the lock of their target file: edits to one file
 * run one at a time (a replace must never compute from a stale read), edits
 * to different files in parallel. The key is the file write_file_atomic acts
 * on: device and inode for hard links (rewritten in place), otherwise its
 * resolved parent plus the name (stable across atomic renames). A missing
 * parent keeps the path as given. 64 stripes keep memory fixed; two files
 * sharing one only wait for each other. */
pthread_mutex_t *mutation_lock(const char *path) {
    static pthread_mutex_t stripes[64] = {[0 ... 63] = PTHREAD_MUTEX_INITIALIZER};
    char expanded[PATH_MAX], dir[PATH_MAX], real[PATH_MAX], key[2 * PATH_MAX];
    const char *k = path;
    if (expand_home(path, expanded, sizeof(expanded)) == 0) {
        k = expanded;
        const char *slash = strrchr(expanded, '/');
        if (!slash) strcpy(dir, ".");
        else if (slash == expanded) strcpy(dir, "/");
        else snprintf(dir, sizeof(dir), "%.*s", (int)(slash - expanded), expanded);
        struct stat st;
        if (lstat(expanded, &st) == 0 && S_ISREG(st.st_mode) && st.st_nlink > 1) {
            snprintf(key, sizeof(key), "%ju:%ju", (uintmax_t)st.st_dev, (uintmax_t)st.st_ino);
            k = key;
        } else if (realpath(dir, real)) {
            snprintf(key, sizeof(key), "%s/%s", real, slash ? slash + 1 : expanded);
            k = key;
        }
    }
    unsigned int h = 2166136261u; /* FNV-1a */
    for (const unsigned char *p = (const unsigned char *)k; *p; p++) h = (h ^ *p) * 16777619u;
    return &stripes[h % 64];
}

static void handle_job_impl(struct tls *t, cJSON *msg, struct job *job);

void handle_job(struct tls *t, cJSON *msg) {
    const char *op = json_cstr(msg, "op", "");
    pthread_mutex_t *mutation = NULL;
    if (strcmp(op, "write") == 0 || strcmp(op, "replace") == 0) mutation = mutation_lock(json_cstr(msg, "path", ""));
    if (mutation) pthread_mutex_lock(mutation);
    const char *id = json_cstr(msg, "id", "");
    struct job *job = job_reserve(id);
    pthread_mutex_lock(&g_job_mu);
    int cancelled = g_stopping || (job && job->cancel);
    pthread_mutex_unlock(&g_job_mu);
    if (!job) send_res(t, id, 0, 1, "", "", "agent is busy");
    else if (cancelled) send_res(t, id, 0, 1, "", "", "cancelled");
    else handle_job_impl(t, msg, job);
    /* Every operation reserves a slot, not just exec. */
    job_clear(job);
    if (mutation) pthread_mutex_unlock(mutation);
}

static void handle_job_impl(struct tls *t, cJSON *msg, struct job *job) {
    char id[16] = {0};
    json_str(msg, "id", id, sizeof(id));
    const char *op = json_cstr(msg, "op", "");
    char out[OUT_CAP];
    char err[OUT_CAP];
    out[0] = err[0] = 0;
    int code = 0;
    if (strcmp(op, "cancel") == 0) return;
    if (strcmp(op, "exec") == 0 || strcmp(op, "exec_stream") == 0) {
        int stream = strcmp(op, "exec_stream") == 0;
        const char *cwd = json_cstr(msg, "cwd", "~");
        const char *cmd = json_cstr(msg, "cmd", "");
        int timeout = json_int(msg, "timeout_ms", 30000);
        char cwd_exp[PATH_MAX];
        if (expand_home(cwd, cwd_exp, sizeof(cwd_exp)) != 0) {
            send_res(t, id, 0, 127, "", "", "invalid cwd");
            return;
        }
        cwd = cwd_exp;
        if (job_cancelled(job)) {
            send_res(t, id, 0, 1, "", "", "cancelled");
            return;
        }
        int timed_out = 0, clipped = 0;
        size_t out_len = 0, err_len = 0;
        /* "env": {"NAME": "value"} is set for this one command only. */
        char *envv[EXEC_ENV_MAX + 1] = {0};
        int envn = 0, env_bad = 0;
        cJSON *item;
        cJSON_ArrayForEach(item, cJSON_GetObjectItemCaseSensitive(msg, "env")) {
            if (envn >= EXEC_ENV_MAX || !cJSON_IsString(item) || !item->string || !item->string[0] || strchr(item->string, '=')) {
                env_bad = 1;
                break;
            }
            size_t len = strlen(item->string) + strlen(item->valuestring) + 2;
            if (!(envv[envn] = malloc(len))) {
                env_bad = 1;
                break;
            }
            snprintf(envv[envn++], len, "%s=%s", item->string, item->valuestring);
        }
        int ran = env_bad ? -1 : run_exec_env(cwd, cmd, timeout, out, EXEC_CAP, err, EXEC_CAP, &code, job, &timed_out, stream, id, &clipped, &out_len, &err_len, envv);
        for (int i = 0; i < envn; i++) {
            explicit_bzero(envv[i], strlen(envv[i]));
            free(envv[i]);
        }
        if (ran != 0) {
            send_res(t, id, 0, 1, "", "", env_bad ? "invalid env" : "exec failed");
            return;
        }
        {
            char ebuf[240];
            const char *emsg = "";
            ebuf[0] = 0;
            if (code != 0) {
                const char *src = err[0] ? err : out;
                if (src && src[0]) {
                    strncpy(ebuf, src, sizeof(ebuf) - 1);
                    ebuf[sizeof(ebuf) - 1] = 0;
                    char *nl = strchr(ebuf, '\n');
                    if (nl) *nl = 0;
                    emsg = ebuf;
                } else {
                    snprintf(ebuf, sizeof(ebuf), "exit %d", code);
                    emsg = ebuf;
                }
            }
            if (timed_out) emsg = "timed out";
            send_res_tmo_len(t, id, code == 0, code, out, out_len, err, err_len, emsg, timed_out, clipped);
        }
        return;
    }
    if (strcmp(op, "pty_open") == 0) {
        /* Holds this worker until the shell exits, so self-update waits. */
        pty_run(id, msg, job);
        return;
    }
    if (strcmp(op, "http") == 0) {
        http_op(t, id, msg, job);
        return;
    }
    if (strcmp(op, "read_binary") == 0) {
        int64_t off = 0, lim = BINARY_CHUNK_MAX;
        if (json_int64(msg, "offset", 0, BINARY_FILE_MAX, &off) < 0 || json_int64(msg, "limit", 1, BINARY_CHUNK_MAX, &lim) < 0) {
            send_res(t, id, 0, 1, "", "", "invalid binary offset or limit");
            return;
        }
        char *js = read_binary(json_cstr(msg, "path", ""), off, (int)lim);
        if (!js) send_res(t, id, 0, 1, "", strerror(errno), "read_binary failed");
        else {
            send_res(t, id, 1, 0, js, "", "");
            free(js);
        }
        return;
    }
    if (strcmp(op, "write_binary") == 0) {
        /* Not under the write/replace mutex: each transfer has its own. */
        write_binary_op(t, id, msg, job->xfer_gen);
        return;
    }
    if (strcmp(op, "read") == 0) {
        const char *path = json_cstr(msg, "path", "");
        int offset = json_int(msg, "offset", 1), limit = json_int(msg, "limit", 200);
        if (json_bool(msg, "page")) {
            int64_t cursor = 0;
            int has_cursor = json_int64(msg, "cursor", 1, TEXT_SCAN_MAX, &cursor);
            const char *expected = json_cstr(msg, "identity", "");
            if (has_cursor < 0 || (has_cursor ? !*expected : cJSON_HasObjectItem(msg, "identity"))) {
                send_res(t, id, 0, 1, "", "", "invalid read cursor or identity");
                return;
            }
            char *js = read_file_page(path, offset, limit, cursor, has_cursor ? expected : NULL);
            if (js) {
                send_res(t, id, 1, 0, js, "", "");
                free(js);
            } else {
                const char *why = errno == EFBIG ? "line exceeds the connector read frame" :
                                  errno == EOVERFLOW ? "read scan exceeds 64 MiB; narrow the offset or use grep" :
                                  errno == EILSEQ ? "file is not UTF-8 text" :
                                  errno == EINVAL ? "read target must be a regular file" :
                                  errno == ERANGE ? "invalid read cursor" :
                                  errno == ESTALE ? "file changed during read; read it again" : strerror(errno);
                send_res(t, id, 0, 1, "", "", why);
            }
            return;
        }
        if (read_file_slice(path, offset, limit, out, sizeof(out)) != 0) {
            const char *why;
            if (errno == EINVAL)
                why = "file is not UTF-8 text (contains NUL bytes)";
            else if (errno == EFBIG)
                why = "read output exceeds 65536 bytes; use a smaller limit or grep";
            else if (errno == EOVERFLOW)
                why = "read scan exceeds 64 MiB; narrow the offset or use grep";
            else
                why = strerror(errno);
            send_res(t, id, 0, 1, "", why, "read failed");
        }
        else
            send_res(t, id, 1, 0, out, "", "");
        return;
    }
    const char *guard = cJSON_GetObjectItemCaseSensitive(msg, "expected_sha256") ? json_cstr(msg, "expected_sha256", "") : NULL;
    if (strcmp(op, "write") == 0) {
        const char *path = json_cstr(msg, "path", "");
        const char *content = json_cstr(msg, "content", "");
        off_t old_size;
        struct stat before;
        if (guard) {
            char *prior;
            size_t len;
            if (load_whole(path, &prior, &len, &before, guard) != 0) {
                send_res(t, id, 0, 1, "", "", "file changed during edit; read it again");
                return;
            }
            free(prior);
        }
        int wr = write_file_atomic_info(path, content, WRITE_FILE_MAX, guard ? &before : NULL, &old_size);
        if (wr != 0) {
            char why[256];
            if (wr == -2)
                snprintf(why, sizeof(why), "write failed: %s; the file may now be partially written, read it before retrying",
                         strerror(errno));
            else if (errno == ESTALE) {
                send_res(t, id, 0, 1, "", "", "file changed during edit; read it again");
                return;
            } else if (errno == EFBIG)
                snprintf(why, sizeof(why), "content exceeds %ld bytes; split the write", WRITE_FILE_MAX);
            else if (errno == EINVAL)
                snprintf(why, sizeof(why), "write target must be a regular file");
            else
                snprintf(why, sizeof(why), "write failed: %s", strerror(errno));
            send_res(t, id, 0, 1, "", why, "write failed");
        } else if (json_bool(msg, "receipt")) {
            snprintf(out, sizeof(out), "{\"existed\":%s,\"old_size\":%jd}", old_size >= 0 ? "true" : "false",
                     old_size >= 0 ? (intmax_t)old_size : 0);
            send_res(t, id, 1, 0, out, "", "");
        } else send_res(t, id, 1, 0, "wrote", "", "");
        return;
    }
    if (strcmp(op, "list") == 0) {
        int clipped = list_dir(json_cstr(msg, "path", "."), out, sizeof(out));
        if (clipped < 0) {
            char why[256];
            snprintf(why, sizeof(why), "list failed: %s", strerror(errno));
            send_res(t, id, 0, 1, "", why, "list failed");
        }
        else send_res_tmo(t, id, 1, 0, out, "", "", 0, clipped);
        return;
    }
    if (strcmp(op, "browse") == 0) {
        char *js = browse_json(json_cstr(msg, "path", "~"));
        if (!js) send_res(t, id, 0, 1, "", "", "browse failed");
        else {
            send_res(t, id, 1, 0, js, "", "");
            free(js);
        }
        return;
    }
    if (strcmp(op, "grep") == 0 || strcmp(op, "glob") == 0) {
        /* The server runs Linux searches as exec commands (rg, or a git/find
         * listing + grep) so they share one implementation with SSH hosts.
         * A native copy here drifted (20 matches per file, 200-char
         * patterns); refuse clearly instead of answering differently. */
        send_res(t, id, 0, 1, "", "", "native grep/glob is not supported on Linux connectors; use exec");
        return;
    }
    if (strcmp(op, "replace") == 0) {
        const char *path = json_cstr(msg, "path", "");
        char *buf = NULL;
        size_t len = 0;
        char expanded[PATH_MAX];
        struct stat before;
        if (expand_home(path, expanded, sizeof(expanded)) != 0) {
            send_res(t, id, 0, 1, "", "", "invalid path");
            return;
        }
        if (lstat(expanded, &before) != 0) {
            send_res(t, id, 0, 1, "", "", errno == ENOENT ? "file does not exist" : "edit target is not readable");
            return;
        }
        if (!S_ISREG(before.st_mode)) {
            send_res(t, id, 0, 1, "", "", "edit target must be a regular file");
            return;
        }
        /* One edit (old/new/replace_all) or an ordered "edits" array applied
         * to the same in-memory text and published once: all or nothing. */
        cJSON *edits = cJSON_GetObjectItemCaseSensitive(msg, "edits");
        int nedits = cJSON_IsArray(edits) ? cJSON_GetArraySize(edits) : 1;
        if (nedits < 1 || nedits > 100) {
            send_res(t, id, 0, 1, "", "", "edits must contain 1 to 100 items");
            return;
        }
        if (load_whole(path, &buf, &len, &before, guard) != 0) {
            char why[288];
            if (errno == ESTALE) {
                send_res(t, id, 0, 1, "", "", "file changed during edit; read it again");
                return;
            }
            if (errno == EFBIG)
                snprintf(why, sizeof(why),
                         "file too large to edit (maximum %ld bytes); apply the change with run_terminal_command",
                         EDIT_FILE_MAX);
            else if (errno == EINVAL)
                snprintf(why, sizeof(why), "file is not UTF-8 text (contains NUL bytes)");
            else if (errno == EAGAIN)
                snprintf(why, sizeof(why), "file grew while reading for edit; read it again");
            else
                snprintf(why, sizeof(why), "read failed: %s", strerror(errno));
            send_res(t, id, 0, 1, "", why, "replace failed");
            return;
        }
        long total = 0;
        for (int i = 0; i < nedits; i++) {
            cJSON *item = cJSON_IsArray(edits) ? cJSON_GetArrayItem(edits, i) : msg;
            const char *old = json_cstr(item, cJSON_IsArray(edits) ? "old_string" : "old", "");
            const char *newv = json_cstr(item, cJSON_IsArray(edits) ? "new_string" : "new", "");
            int all = json_bool(item, "replace_all");
            char why[320];
            long reps = 0;
            if (apply_edit(&buf, &len, old, newv, all, &reps, why, sizeof(why)) != 0) {
                free(buf);
                char msgbuf[400];
                if (cJSON_IsArray(edits))
                    snprintf(msgbuf, sizeof(msgbuf), "edit %d of %d: %s; no edits were applied", i + 1, nedits, why);
                else
                    snprintf(msgbuf, sizeof(msgbuf), "%s", why);
                send_res(t, id, 0, 1, "", "", msgbuf);
                return;
            }
            total += reps;
        }
        int wr = write_file_atomic_limit(path, buf, EDIT_FILE_MAX, &before);
        if (!wr && json_bool(msg, "receipt")) {
            int n = text_prefix(buf, len, 2000, 1);
            buf[n < 0 ? 0 : n] = 0;
            cJSON *result = cJSON_CreateObject();
            cJSON_AddNumberToObject(result, "count", total);
            cJSON_AddStringToObject(result, "sample", buf);
            char *js = cJSON_PrintUnformatted(result);
            cJSON_Delete(result);
            free(buf);
            snprintf(out, sizeof(out), "{\"count\":%ld,\"sample\":\"\"}", total);
            send_res(t, id, 1, 0, js ? js : out, "", "");
            free(js);
            return;
        }
        free(buf);
        if (wr == -1 && errno == ESTALE) {
            send_res(t, id, 0, 1, "", "", "file changed during edit; read it again");
            return;
        }
        if (wr != 0) {
            char why[288];
            if (wr == -2)
                snprintf(why, sizeof(why), "write failed: %s; the file may now be partially written, read it before retrying",
                         strerror(errno));
            else if (errno == EFBIG)
                snprintf(why, sizeof(why), "replacement too large (maximum %ld bytes)", EDIT_FILE_MAX);
            else
                snprintf(why, sizeof(why), "write failed: %s", strerror(errno));
            send_res(t, id, 0, 1, "", why, "replace failed");
        }
        else {
            snprintf(out, sizeof(out), "%ld replacement(s)", total);
            send_res(t, id, 1, 0, out, "", "");
        }
        return;
    }
    /* op=kill removed: it read its target from "id", which is the job's own
     * id - it could only ever cancel itself. Cancellation arrives as the
     * "cancel" frame in session_loop. */
    send_res(t, id, 0, 1, "", "", "unknown op");
}

static int held_add(char ids[JOBS_HELD_MAX][16], int n, const char *id) {
    if (!id[0]) return n;
    for (int i = 0; i < n; i++)
        if (strcmp(ids[i], id) == 0) return n;
    memcpy(ids[n], id, sizeof(ids[n]));
    return n + 1;
}

/* Queued, running, or ended with output or a result not sent yet: a server
 * that restarted goes on with these. Jobs before outputs, as in agent_idle;
 * for the network thread, which alone takes frames out of the queue. */
int jobs_held(char ids[JOBS_HELD_MAX][16]) {
    int n = 0;
    pthread_mutex_lock(&g_job_mu);
    for (int i = 0; i < MAX_JOBS; i++) n = held_add(ids, n, g_jobs[i].id);
    pthread_mutex_unlock(&g_job_mu);
    pthread_mutex_lock(&g_out_mu);
    for (int i = 0; i < g_out_n; i++) n = held_add(ids, n, g_outq[(g_out_head + i) % OUT_QMAX].id);
    pthread_mutex_unlock(&g_out_mu);
    return n;
}

/* No queued results and no running/queued jobs: safe to execv() into an
 * update without orphaning in-flight work. */
int agent_idle(void) {
    /* Order matters: a worker enqueues its result (g_out_mu) strictly before
     * dropping g_busy (g_job_mu). Sampling jobs first, then outputs, cannot
     * miss work: jobs==0 implies every completed job is already counted in
     * g_out_n. The previous outputs-first order could observe out_n==0, then
     * a completion enqueued, then jobs==0, and report idle while a result was
     * still queued - and maybe_update's execv would discard it. */
    pthread_mutex_lock(&g_job_mu);
    int jobs = g_qcount + g_busy;
    pthread_mutex_unlock(&g_job_mu);
    pthread_mutex_lock(&g_out_mu);
    int out_n = g_out_n;
    pthread_mutex_unlock(&g_out_mu);
    return out_n == 0 && jobs == 0 && !xfer_busy();
}
