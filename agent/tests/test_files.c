/* Exercise the real connector functions, without starting a connector. */
#include "../src/agent.h"
#include "../src/edit.h"
#include "../src/files.h"
#include "../src/jobs.h"
#include "../src/net.h"
#include "../src/outq.h"
#include "../src/update.h"
#include <assert.h>
#include <dirent.h>
#include <fcntl.h>
#include <signal.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <time.h>
#include "../src/config.h"

/* Independent of the agent's own UTF-8 helpers: the check the server's
 * WebSocket text-frame decoder applies. */
static int valid_utf8(const unsigned char *s, size_t n) {
    for (size_t i = 0; i < n;) {
        unsigned char c = s[i];
        size_t len = c < 0x80 ? 1 : c >= 0xC2 && c <= 0xDF ? 2 : c >= 0xE0 && c <= 0xEF ? 3 : c >= 0xF0 && c <= 0xF4 ? 4 : 0;
        if (!len || len > n - i) return 0;
        for (size_t k = 1; k < len; k++)
            if ((s[i + k] & 0xC0) != 0x80) return 0;
        i += len;
    }
    return 1;
}

static const char *save_on_sync;
int __real_fsync(int fd);
int __wrap_fsync(int fd) {
    if (save_on_sync) {
        FILE *editor = fopen(save_on_sync, "w");
        assert(editor && fputs("editor save", editor) >= 0 && fclose(editor) == 0);
        save_on_sync = NULL;
    }
    return __real_fsync(fd);
}

static const char *grow_after_ftell;
long __real_ftell(FILE *f);
long __wrap_ftell(FILE *f) {
    long size = __real_ftell(f);
    if (grow_after_ftell) {
        FILE *append = fopen(grow_after_ftell, "a");
        assert(append && fputs("more", append) >= 0 && fclose(append) == 0);
        grow_after_ftell = NULL;
    }
    return size;
}

static void *run_job(void *msg) {
    handle_job(NULL, msg);
    return NULL;
}

static cJSON *file_job(const char *path, const char *args, const char *identity, const char *failure) {
    cJSON *msg = cJSON_Parse(args);
    assert(msg);
    cJSON_AddStringToObject(msg, "id", "file-page");
    cJSON_AddStringToObject(msg, "path", path);
    if (identity) cJSON_AddStringToObject(msg, "identity", identity);
    int at = g_out_tail;
    handle_job(NULL, msg);
    cJSON_Delete(msg);
    assert(g_out_tail == (at + 1) % OUT_QMAX);
    cJSON *res = cJSON_ParseWithLength((char *)g_outq[at].data, g_outq[at].n);
    assert(res && !json_bool(res, "truncated"));
    const char *out = json_cstr(res, "out", "");
    cJSON *payload = NULL;
    if (failure) {
        assert(!json_bool(res, "ok") && !*out && strstr(json_cstr(res, "error", ""), failure));
    } else {
        assert(json_bool(res, "ok") && strlen(out) <= 262144);
        payload = cJSON_Parse(out);
        assert(payload);
    }
    cJSON_Delete(res);
    return payload;
}

static void read_pages(const char *path) {
    char line[TEXT_PAGE_MAX + 1];
    memset(line, '"', TEXT_PAGE_MAX - 2);
    strcpy(line + TEXT_PAGE_MAX - 2, "\r\n");
    FILE *f = fopen(path, "wb");
    assert(f && fputs("é\n", f) >= 0 && fputs(line, f) >= 0 && fputs("tail", f) >= 0 && !fclose(f));
    cJSON *first = file_job(path, "{\"op\":\"read\",\"page\":true,\"offset\":2}", NULL, NULL);
    const char *identity = json_cstr(first, "identity", "");
    assert(*identity && !json_bool(first, "eof") && !strcmp(json_cstr(first, "text", ""), line));
    int cursor = json_int(first, "cursor", -1);
    assert(cursor == TEXT_PAGE_MAX + 3);
    char next[128];
    snprintf(next, sizeof(next), "{\"op\":\"read\",\"page\":true,\"offset\":3,\"cursor\":%d}", cursor);
    cJSON *last = file_job(path, next, identity, NULL);
    assert(!strcmp(identity, json_cstr(last, "identity", "")) && json_bool(last, "eof"));
    assert(!strcmp(json_cstr(last, "text", ""), "tail") && json_int(last, "cursor", -1) == cursor + 4);
    cJSON_Delete(last);
    file_job(path, next, NULL, "cursor");
    file_job(path, "{\"op\":\"read\",\"page\":true,\"cursor\":1}", identity, "cursor");
    file_job(path, "{\"op\":\"read\",\"page\":true,\"cursor\":3.5}", identity, "cursor");
    file_job(path, "{\"op\":\"read\",\"page\":true,\"cursor\":67108865}", identity, "cursor");
    assert(write_file_atomic(path, "changed") == 0);
    file_job(path, next, identity, "changed");
    cJSON_Delete(first);
    f = fopen(path, "wb");
    assert(f && fputs("x", f) >= 0 && fputs(line, f) >= 0 && !fclose(f));
    file_job(path, "{\"op\":\"read\",\"page\":true}", NULL, "read frame");
    cJSON *receipt = file_job(path, "{\"op\":\"replace\",\"old\":\"x\",\"new\":\"z\",\"receipt\":true}", NULL, NULL);
    assert(json_int(receipt, "count", -1) == 1 && !strcmp(json_cstr(receipt, "sample", "missing"), ""));
    cJSON_Delete(receipt);
    assert(write_file_atomic(path, "bad\xff") == 0);
    file_job(path, "{\"op\":\"read\",\"page\":true}", NULL, "not UTF-8");
    assert(!unlink(path));
}

static void mutation_receipts(const char *dir) {
    char sub[PATH_MAX], path[PATH_MAX + 8];
    snprintf(sub, sizeof(sub), "%s/new", dir);
    snprintf(path, sizeof(path), "%s/file", sub);
    cJSON *r = file_job(path, "{\"op\":\"write\",\"receipt\":true,\"content\":\"é\"}", NULL, NULL);
    assert(cJSON_IsFalse(cJSON_GetObjectItem(r, "existed")) && json_int(r, "old_size", -1) == 0);
    cJSON_Delete(r);
    r = file_job(path, "{\"op\":\"write\",\"receipt\":true,\"content\":\"a\\r\\na\\r\\n\"}", NULL, NULL);
    assert(json_bool(r, "existed") && json_int(r, "old_size", -1) == 2);
    cJSON_Delete(r);
    const char *edit = "{\"op\":\"replace\",\"receipt\":true,\"old\":\"a\",\"new\":\"x\\ny\",\"replace_all\":true}";
    r = file_job(path, edit, NULL, NULL);
    assert(json_int(r, "count", -1) == 2 && !strcmp(json_cstr(r, "sample", ""), "x\r\ny\r\nx\r\ny\r\n"));
    cJSON_Delete(r);
    file_job(path, edit, NULL, "not found");
    assert(!unlink(path) && !rmdir(sub));
}

static void guarded_edits(const char *path) {
    const char *write = "{\"op\":\"write\",\"receipt\":true,\"content\":\"abc\",\"expected_sha256\":"
                        "\"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855\"}";
    const char *replace = "{\"op\":\"replace\",\"receipt\":true,\"old\":\"abc\",\"new\":\"d\",\"expected_sha256\":"
                          "\"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad\"}";
    char out[64];
    file_job(path, write, NULL, "changed during edit");
    assert(access(path, F_OK) == -1 && errno == ENOENT);
    assert(write_file_atomic(path, "") == 0);
    cJSON_Delete(file_job(path, write, NULL, NULL));
    file_job(path, write, NULL, "changed during edit");
    cJSON_Delete(file_job(path, replace, NULL, NULL));
    assert(read_file_slice(path, 1, 1, out, sizeof(out)) == 0 && !strcmp(out, "d"));
    assert(write_file_atomic(path, "extra\nabc") == 0);
    file_job(path, replace, NULL, "changed during edit");
    assert(read_file_slice(path, 1, 2, out, sizeof(out)) == 0 && !strcmp(out, "extra\nabc"));
    assert(write_file_atomic(path, "") == 0);
    save_on_sync = path;
    file_job(path, write, NULL, "changed during edit");
    assert(!save_on_sync && read_file_slice(path, 1, 1, out, sizeof(out)) == 0 && !strcmp(out, "editor save"));
    assert(unlink(path) == 0);
}

static void linked_edits(const char *dir) {
    char a[PATH_MAX], b[PATH_MAX], out[128];
    snprintf(a, sizeof(a), "%s/link-a", dir);
    snprintf(b, sizeof(b), "%s/link-b", dir);
    assert(write_file_atomic(a, "a\r\nb\r\n") == 0 && link(a, b) == 0);
    /* An edit through either name must wait for the same in-place writer. */
    pthread_mutex_t *mu = mutation_lock(a);
    pthread_mutex_lock(mu);
    assert(pthread_mutex_trylock(mutation_lock(b)) == EBUSY);
    pthread_mutex_unlock(mu);
    cJSON *edit = cJSON_CreateObject();
    cJSON_AddStringToObject(edit, "id", "linked");
    cJSON_AddStringToObject(edit, "op", "replace");
    cJSON_AddStringToObject(edit, "path", b);
    cJSON_AddStringToObject(edit, "old", "\nb");
    cJSON_AddStringToObject(edit, "new", "\nc");
    handle_job(NULL, edit);
    cJSON_Delete(edit);
    assert(read_file_slice(a, 1, 10, out, sizeof(out)) == 0 && !strcmp(out, "a\r\nc\r\n"));
    assert(unlink(a) == 0 && unlink(b) == 0);
}

int main(void) {
    char dir[] = "/tmp/fuse-files-XXXXXX";
    assert(mkdtemp(dir));
    linked_edits(dir);
    char path[PATH_MAX], link[PATH_MAX], out[65536];
    snprintf(path, sizeof(path), "%s/file", dir);
    snprintf(link, sizeof(link), "%s/link", dir);
    read_pages(path);
    guarded_edits(path);
    mutation_receipts(dir);
    assert(write_file_atomic(path, "original") == 0);
    struct stat original;
    assert(lstat(path, &original) == 0);
    save_on_sync = path;
    assert(write_file_atomic_limit(path, "stale", EDIT_FILE_MAX, &original) == -1 && errno == ESTALE);
    assert(!save_on_sync && read_file_slice(path, 1, 1, out, sizeof(out)) == 0 && !strcmp(out, "editor save"));
    assert(unlink(path) == 0);
    assert(write_file_atomic(path, "alpha\r\nbeta\r\n") == 0);
    {
        /* A new file gets 0666 minus the umask, which is read once. */
        mode_t um = umask(0);
        umask(um);
        struct stat nst;
        assert(stat(path, &nst) == 0 && (nst.st_mode & 0777) == (0666 & ~um) && current_umask() == um);
    }
    assert(chmod(path, 0751) == 0);
    assert(write_file_atomic(path, "changed\n") == 0);
    struct stat st;
    assert(stat(path, &st) == 0 && (st.st_mode & 0777) == 0751);
    assert(symlink(path, link) == 0);
    assert(write_file_atomic(link, "wrong") != 0);
    assert(read_file_slice(path, 1, 10, out, sizeof(out)) == 0);
    assert(strcmp(out, "changed\n") == 0);
    assert(read_file_slice(dir, 1, 10, out, sizeof(out)) != 0);
    {
        /* Through an opened parent: a symlinked folder still works, a new
         * subfolder is made, and no temp file is left behind. */
        char sub[64], via[64], deep[128];
        snprintf(sub, sizeof(sub), "%s/sub", dir);
        snprintf(via, sizeof(via), "%s/via", dir);
        assert(mkdir(sub, 0755) == 0 && symlink(sub, via) == 0);
        snprintf(deep, sizeof(deep), "%s/f", via);
        assert(write_file_atomic(deep, "one\n") == 0);
        snprintf(deep, sizeof(deep), "%s/new/g", sub);
        assert(write_file_atomic(deep, "two\n") == 0);
        snprintf(deep, sizeof(deep), "%s/", sub);
        assert(write_file_atomic(deep, "x") != 0 && errno == EINVAL);
        snprintf(deep, sizeof(deep), "%s/f", sub);
        assert(read_file_slice(deep, 1, 10, out, sizeof(out)) == 0 && strcmp(out, "one\n") == 0);
        DIR *d = opendir(sub);
        assert(d);
        for (struct dirent *e; (e = readdir(d));) assert(strncmp(e->d_name, ".fuse-", 6) != 0);
        closedir(d);
        assert(unlink(deep) == 0 && unlink(via) == 0);
        snprintf(deep, sizeof(deep), "%s/new/g", sub);
        assert(unlink(deep) == 0);
        snprintf(deep, sizeof(deep), "%s/new", sub);
        assert(rmdir(deep) == 0 && rmdir(sub) == 0);
    }
    FILE *f = fopen(path, "wb");
    assert(f);
    for (int i = 0; i < 20000; i++) assert(fputs("prefix\n", f) >= 0);
    assert(fputs("wanted\n", f) >= 0);
    assert(fclose(f) == 0);
    assert(read_file_slice(path, 20001, 1, out, sizeof(out)) == 0);
    assert(strcmp(out, "wanted\n") == 0);
    /* Byte clipping must be an error, never successful partial file text. */
    assert(read_file_slice(path, 1, 400, out, 10) != 0);
    assert(out[0] == 0);
    char small[64];
    assert(read_file_slice(path, 1, 400, small, sizeof(small)) != 0);
    assert(errno == EFBIG);
    f = fopen(path, "wb");
    assert(f);
    assert(fwrite("a\0b", 1, 3, f) == 3);
    assert(fclose(f) == 0);
    char *whole = NULL;
    size_t len = 0;
    assert(load_whole(path, &whole, &len, NULL, NULL) != 0);
    assert(read_file_slice(path, 1, 10, out, sizeof(out)) != 0);
    file_job(path, "{\"op\":\"read\",\"page\":true}", NULL, "not UTF-8");
    /* File jobs release their reservation, including cancelled queued writes. */
    cJSON *msg = cJSON_CreateObject();
    cJSON_AddStringToObject(msg, "id", "filejob");
    cJSON_AddStringToObject(msg, "op", "write");
    cJSON_AddStringToObject(msg, "path", path);
    cJSON_AddStringToObject(msg, "content", "saved");
    handle_job(NULL, msg);
    for (int i = 0; i < MAX_JOBS; i++) assert(g_jobs[i].id[0] == 0);
    struct job *cancelled = job_reserve("filejob");
    cancelled->cancel = 1;
    cJSON_ReplaceItemInObject(msg, "content", cJSON_CreateString("wrong"));
    handle_job(NULL, msg);
    assert(read_file_slice(path, 1, 10, out, sizeof(out)) == 0);
    assert(strcmp(out, "saved") == 0);
    for (int i = 0; i < MAX_JOBS; i++) assert(g_jobs[i].id[0] == 0);
    cJSON_Delete(msg);
    /* Intake refuses a live duplicate id instead of sharing its slot. */
    assert(job_admit("dupjob") == 1);
    assert(job_admit("dupjob") == 0);
    struct job *dup = job_reserve("dupjob");
    memset(dup, 0, sizeof(*dup));
    assert(job_admit("dupjob") == 1);
    memset(job_reserve("dupjob"), 0, sizeof(struct job));
    /* replace op: LF-only old_string against a CRLF file is converted, not failed. */
    cJSON *rep = cJSON_CreateObject();
    cJSON_AddStringToObject(rep, "id", "repl1");
    cJSON_AddStringToObject(rep, "op", "replace");
    cJSON_AddStringToObject(rep, "path", path);
    cJSON_AddStringToObject(rep, "old", "saved");
    cJSON_AddStringToObject(rep, "new", "stored");
    handle_job(NULL, rep);
    for (int i = 0; i < MAX_JOBS; i++) assert(g_jobs[i].id[0] == 0);
    assert(read_file_slice(path, 1, 10, out, sizeof(out)) == 0);
    assert(strcmp(out, "stored") == 0);
    cJSON_Delete(rep);
    assert(write_file_atomic(path, "alpha\r\nbeta\r\n") == 0);
    rep = cJSON_CreateObject();
    cJSON_AddStringToObject(rep, "id", "repl2");
    cJSON_AddStringToObject(rep, "op", "replace");
    cJSON_AddStringToObject(rep, "path", path);
    cJSON_AddStringToObject(rep, "old", "alpha\nbeta\n");
    cJSON_AddStringToObject(rep, "new", "one\ntwo\n");
    handle_job(NULL, rep);
    for (int i = 0; i < MAX_JOBS; i++) assert(g_jobs[i].id[0] == 0);
    assert(read_file_slice(path, 1, 10, out, sizeof(out)) == 0);
    assert(strcmp(out, "one\r\ntwo\r\n") == 0);
    cJSON_Delete(rep);
    /* Mixed endings: LF old_string spans CRLF and LF lines; new takes CRLF.
     * A single-line old keeps its own line's ending in new. */
    {
        char *t = strdup("a\r\nb\nc\r\nd\n");
        size_t tl = strlen(t);
        long reps = 0;
        char why[320];
        assert(apply_edit(&t, &tl, "a\nb\nc", "x\ny", 0, &reps, why, sizeof(why)) == 0);
        assert(strcmp(t, "x\r\ny\r\nd\n") == 0 && reps == 1);
        assert(apply_edit(&t, &tl, "d", "p\nq", 0, &reps, why, sizeof(why)) == 0);
        assert(strcmp(t, "x\r\ny\r\np\nq\n") == 0);
        assert(apply_edit(&t, &tl, "x", "m\nn", 0, &reps, why, sizeof(why)) == 0);
        assert(strcmp(t, "m\r\nn\r\ny\r\np\nq\n") == 0);
        assert(apply_edit(&t, &tl, "n\ny", "z", 1, &reps, why, sizeof(why)) == 0);
        assert(strcmp(t, "m\r\nz\r\np\nq\n") == 0 && tl == strlen(t));
        assert(apply_edit(&t, &tl, "q\nr", "z", 0, &reps, why, sizeof(why)) != 0);
        assert(strstr(why, "not found"));
        free(t);
        t = strdup("a\r\nb\na\nb\r\n");
        tl = strlen(t);
        assert(apply_edit(&t, &tl, "a\nb", "x", 0, &reps, why, sizeof(why)) != 0);
        assert(strstr(why, "not unique (2"));
        free(t);
        /* Overlapping occurrences are ambiguous too (as on the server);
         * replace_all keeps non-overlapping, left-to-right semantics. */
        const char *texts[] = {"}\n}\n}\n", "}\r\n}\r\n}\r\n", "aaa"};
        const char *olds[] = {"}\n}\n", "}\n}\n", "aa"};
        for (int i = 0; i < 3; i++) {
            t = strdup(texts[i]);
            tl = strlen(t);
            assert(apply_edit(&t, &tl, olds[i], "x", 0, &reps, why, sizeof(why)) != 0);
            assert(strstr(why, "not unique (2"));
            assert(strcmp(t, texts[i]) == 0);
            free(t);
        }
        t = strdup("aaa");
        tl = strlen(t);
        assert(apply_edit(&t, &tl, "aa", "x", 1, &reps, why, sizeof(why)) == 0);
        assert(strcmp(t, "xa") == 0 && reps == 1);
        free(t);
    }
    /* crlf_expand: deterministic LF -> CRLF, embedded CR untouched. */
    {
        char *e = crlf_expand("a\nb\r\nc", 6);
        assert(e && strcmp(e, "a\r\nb\r\nc") == 0);
        free(e);
    }
    /* Oversize file: load_whole reports EFBIG so the replace op can say why. */
    f = fopen(path, "wb");
    assert(f);
    {
        char blk[65536];
        memset(blk, 'x', sizeof(blk));
        long left = EDIT_FILE_MAX + 1;
        while (left > 0) {
            long n = left < (long)sizeof(blk) ? left : (long)sizeof(blk);
            assert(fwrite(blk, 1, (size_t)n, f) == (size_t)n);
            left -= n;
        }
    }
    assert(fclose(f) == 0);
    whole = NULL;
    len = 0;
    assert(load_whole(path, &whole, &len, NULL, NULL) != 0);
    assert(errno == EFBIG);
    /* A file inside the edit ceiling loads whole and is editable end to end. */
    f = fopen(path, "wb");
    assert(f);
    for (int i = 0; i < 400001; i++) assert(fputc('y', f) != EOF);
    assert(fclose(f) == 0);
    assert(load_whole(path, &whole, &len, NULL, NULL) == 0);
    assert(len == 400001);
    free(whole);
    assert(write_file_atomic(path, "final\n") == 0);
    /* H1: a failed flush (no live socket) must leave frames queued. */
    int queued = g_out_n;
    assert(out_enqueue(1, (const unsigned char *)"abc", 3) == 0);
    assert(out_enqueue(1, (const unsigned char *)"de", 2) == 0);
    assert(out_flush(NULL) == -1);
    assert(g_out_n == queued + 2);
    /* Update gate: strictly newer versions only. */
    assert(ver_newer("1.2.1", "1.2.0") == 1);
    assert(ver_newer("2.0", "1.9.9") == 1);
    assert(ver_newer("1.2.0", "1.2.0") == 0);
    assert(ver_newer("1.1.9", "1.2.0") == 0);
    assert(ver_newer("garbage", "1.0.0") == 0);
    /* A served binary identical to the running one is not an update. */
    {
        char self[PATH_MAX];
        snprintf(self, sizeof(self), "%s/self", dir);
        assert(write_file_atomic(self, "abc") == 0);
        assert(update_is_self(self, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"));
        assert(!update_is_self(self, "0000000000000000000000000000000000000000000000000000000000000000"));
        assert(!update_is_self("/nonexistent/fuse-agent", "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"));
        assert(unlink(self) == 0);
    }
    /* b64 must refuse undersized output buffers. */
    {
        unsigned char bin[3] = {1, 2, 3};
        char b64ok[8];
        char b64small[4];
        assert(b64(bin, 3, b64ok, sizeof(b64ok)) == 0);
        assert(b64(bin, 3, b64small, sizeof(b64small)) == -1);
    }
    /* Truncation tracks output clipping, not file content: a file that
     * mentions the marker text must still read back as complete. */
    f = fopen(path, "wb");
    assert(f);
    assert(fputs("int clipped = (out && strstr(out, \"[fuse-agent: output truncated]\")) ||\n", f) >= 0);
    assert(fclose(f) == 0);
    {
        cJSON *rd = cJSON_CreateObject();
        cJSON_AddStringToObject(rd, "id", "rdjob");
        cJSON_AddStringToObject(rd, "op", "read");
        cJSON_AddStringToObject(rd, "path", path);
        cJSON_AddNumberToObject(rd, "offset", 1);
        cJSON_AddNumberToObject(rd, "limit", 10);
        int before = g_out_n;
        handle_job(NULL, rd);
        cJSON_Delete(rd);
        assert(g_out_n == before + 1);
        int last = (g_out_tail + OUT_QMAX - 1) % OUT_QMAX;
        char frame[4096];
        assert(g_outq[last].n < sizeof(frame));
        memcpy(frame, g_outq[last].data, g_outq[last].n);
        frame[g_outq[last].n] = 0;
        cJSON *res = cJSON_Parse(frame);
        assert(res);
        assert(cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(res, "ok")));
        assert(cJSON_IsFalse(cJSON_GetObjectItemCaseSensitive(res, "truncated")));
        cJSON_Delete(res);
    }
    /* A failed exec's error line is raw command output: a non-UTF-8 byte, or
     * a multibyte character cut by the 239-byte clip, must not make the res
     * frame invalid UTF-8 (the server closes the socket with 1007). */
    {
        char longcmd[512];
        char *w = stpcpy(longcmd, "printf '");
        memset(w, 'a', 237);
        strcpy(w + 237, "\\344\\270\\255\\n' >&2; exit 1");
        const char *cmds[] = {"printf \"ls: '\\351t\\351'\\n\" >&2; exit 2", longcmd};
        for (int i = 0; i < 2; i++) {
            cJSON *ex = cJSON_CreateObject();
            cJSON_AddStringToObject(ex, "id", "exjob");
            cJSON_AddStringToObject(ex, "op", "exec");
            cJSON_AddStringToObject(ex, "cwd", dir);
            cJSON_AddStringToObject(ex, "cmd", cmds[i]);
            int before = g_out_n;
            handle_job(NULL, ex);
            cJSON_Delete(ex);
            assert(g_out_n == before + 1);
            int last = (g_out_tail + OUT_QMAX - 1) % OUT_QMAX;
            assert(valid_utf8(g_outq[last].data, g_outq[last].n));
            cJSON *res = cJSON_ParseWithLength((const char *)g_outq[last].data, g_outq[last].n);
            const char *error = json_cstr(res, "error", NULL);
            assert(error);
            if (i == 0) assert(!strcmp(error, "ls: '\xef\xbf\xbdt\xef\xbf\xbd'"));
            else assert(strspn(error, "a") == 237);
            cJSON_Delete(res);
        }
    }
    /* A lone control frame must be handed back to the session loop. Reading
     * on for a next frame blocks for the I/O timeout and drops the session. */
    {
        struct tls t;
        memset(&t, 0, sizeof(t));
        t.fd = -1;
        unsigned char frame[] = {0x89, 0x03, 'a', 'b', 'c'};
        memcpy(t.pb, frame, sizeof(frame));
        t.pb_len = sizeof(frame);
        t.pb_off = 0;
        int op = 0;
        size_t n = 0;
        char *msg = ws_read_text(&t, &op, &n);
        assert(msg);
        assert(op == 9);
        assert(n == 3);
        assert(memcmp(msg, "abc", 3) == 0);
        free(msg);
    }
    /* A FIFO with no writer is refused at once, never blocks a worker. */
    {
        char fifo[PATH_MAX];
        snprintf(fifo, sizeof(fifo), "%s/fifo", dir);
        assert(mkfifo(fifo, 0600) == 0);
        assert(read_file_slice(fifo, 1, 10, out, sizeof(out)) != 0);
        file_job(fifo, "{\"op\":\"read\",\"page\":true}", NULL, "regular file");
        char *buf = NULL;
        size_t blen = 0;
        assert(load_whole(fifo, &buf, &blen, NULL, NULL) != 0);
        assert(unlink(fifo) == 0);
    }
    /* Output bytes become valid UTF-8 JSON: good sequences pass, a stray
     * byte becomes U+FFFD, and a split character is held for the next read. */
    {
        const char raw[] = "ok \xc3\xa9 \xff \xe2\x82";
        cJSON *s = json_string_bytes(raw, sizeof(raw) - 1);
        assert(s && strcmp(s->valuestring, "\"ok \xc3\xa9 \\ufffd \\ufffd\\ufffd\"") == 0);
        cJSON_Delete(s);
        assert(utf8_incomplete_tail("ab\xe2\x82", 4) == 2);
        assert(utf8_incomplete_tail("ab\xe2\x82\xac", 5) == 0);
        assert(utf8_incomplete_tail("ab\xf0", 3) == 1);
        assert(utf8_incomplete_tail("abc", 3) == 0);
    }
    /* A failed in-place rewrite (hard-linked file, write past RLIMIT_FSIZE
     * standing in for ENOSPC) puts the old bytes back, not a truncated file;
     * a failed config save leaves the previous config intact. */
    {
        char hard[PATH_MAX], twin[PATH_MAX], conf[PATH_MAX], back[64];
        snprintf(hard, sizeof(hard), "%s/hard", dir);
        snprintf(twin, sizeof(twin), "%s/twin", dir);
        snprintf(conf, sizeof(conf), "%s/agent.conf", dir);
        assert(write_file_atomic(hard, "abc") == 0);
        assert(linkat(AT_FDCWD, hard, AT_FDCWD, twin, 0) == 0); /* `link` is shadowed here */
        assert(config_update(conf, "https://fuse.test", "fa_token", NULL, 0, -1) == 0);
        signal(SIGXFSZ, SIG_IGN);
        struct rlimit old, lim;
        assert(getrlimit(RLIMIT_FSIZE, &old) == 0);
        lim.rlim_cur = 16; /* soft limit only: the hard one could not be raised back */
        lim.rlim_max = old.rlim_max;
        assert(setrlimit(RLIMIT_FSIZE, &lim) == 0);
        assert(write_file_atomic(hard, "a much longer replacement that does not fit") == -1); /* restored */
        const char *drop[] = {"fa_token"};
        assert(config_update(conf, "https://fuse.test", "fa_a_much_longer_replacement_token", drop, 1, -1) != 0);
        assert(setrlimit(RLIMIT_FSIZE, &old) == 0);
        assert(read_file_slice(hard, 1, 10, back, sizeof(back)) == 0 && strcmp(back, "abc") == 0);
        /* A write refused before its first byte (and so is the restore): the
         * old bytes stay, the file is not left empty. */
        lim.rlim_cur = 0;
        assert(setrlimit(RLIMIT_FSIZE, &lim) == 0);
        /* The restore cannot be confirmed either: reported as maybe partial. */
        assert(write_file_atomic(hard, "xyz") == -2);
        assert(setrlimit(RLIMIT_FSIZE, &old) == 0);
        assert(read_file_slice(hard, 1, 10, back, sizeof(back)) == 0 && strcmp(back, "abc") == 0);
        g_token[0] = 0;
        assert(load_config(conf, 0) == 0 && strcmp(g_token, "fa_token") == 0);
        char lock[PATH_MAX + 8];
        snprintf(lock, sizeof(lock), "%s.lock", conf);
        assert(unlink(twin) == 0 && unlink(hard) == 0 && unlink(conf) == 0 && unlink(lock) == 0);
    }
    char *grown = NULL;
    size_t grown_len = 0;
    grow_after_ftell = path;
    assert(load_whole(path, &grown, &grown_len, NULL, NULL) == -1 && errno == EAGAIN);
    assert(!grow_after_ftell && !grown);
    assert(unlink(link) == 0);
    assert(unlink(path) == 0);
    /* write and replace serialize per file: every spelling of one file
     * shares its lock, and a write held on one file does not stall another. */
    {
        char sub[PATH_MAX], via[PATH_MAX], held[PATH_MAX + 16], same[PATH_MAX + 16], other[PATH_MAX + 16];
        snprintf(sub, sizeof(sub), "%s/locks", dir);
        snprintf(via, sizeof(via), "%s/locks-via", dir);
        assert(mkdir(sub, 0700) == 0 && symlink(sub, via) == 0);
        snprintf(held, sizeof(held), "%s/held", sub);
        snprintf(same, sizeof(same), "%s/./held", via);
        assert(mutation_lock(same) == mutation_lock(held));
        int i = 0;
        do snprintf(other, sizeof(other), "%s/other%d", sub, i++);
        while (mutation_lock(other) == mutation_lock(held));
        cJSON *late = cJSON_CreateObject(), *free_write = cJSON_CreateObject();
        cJSON_AddStringToObject(late, "id", "lockheld");
        cJSON_AddStringToObject(late, "op", "write");
        cJSON_AddStringToObject(late, "path", same);
        cJSON_AddStringToObject(late, "content", "late");
        cJSON_AddStringToObject(free_write, "id", "lockfree");
        cJSON_AddStringToObject(free_write, "op", "write");
        cJSON_AddStringToObject(free_write, "path", other);
        cJSON_AddStringToObject(free_write, "content", "free");
        pthread_mutex_lock(mutation_lock(held));
        pthread_t held_th, free_th;
        assert(pthread_create(&held_th, NULL, run_job, late) == 0);
        assert(pthread_create(&free_th, NULL, run_job, free_write) == 0);
        struct timespec until;
        clock_gettime(CLOCK_REALTIME, &until);
        until.tv_sec += 5;
        assert(pthread_timedjoin_np(free_th, NULL, &until) == 0);
        assert(read_file_slice(other, 1, 10, out, sizeof(out)) == 0 && strcmp(out, "free") == 0);
        assert(access(held, F_OK) != 0);
        pthread_mutex_unlock(mutation_lock(held));
        assert(pthread_join(held_th, NULL) == 0);
        assert(read_file_slice(held, 1, 10, out, sizeof(out)) == 0 && strcmp(out, "late") == 0);
        cJSON_Delete(late);
        cJSON_Delete(free_write);
        assert(unlink(held) == 0 && unlink(other) == 0 && unlink(via) == 0 && rmdir(sub) == 0);
    }
    /* More than the old 400-entry readdir cap: the listing is the sorted
     * start of the directory, not an arbitrary subset. */
    {
        char many[PATH_MAX], f[PATH_MAX + 16];
        snprintf(many, sizeof(many), "%s/many", dir);
        assert(mkdir(many, 0700) == 0);
        for (int i = 999; i >= 0; i--) {
            snprintf(f, sizeof(f), "%s/f%03d", many, i);
            int fd = open(f, O_CREAT | O_WRONLY, 0600);
            assert(fd >= 0);
            close(fd);
        }
        assert(list_dir(many, out, sizeof(out)) == 0);
        assert(!strncmp(out, "f000\nf001\nf002\n", 15));
        char *js = browse_json(many);
        assert(js && strstr(js, "\"name\":\"f000\"") && strstr(js, "\"name\":\"f399\"") && !strstr(js, "f400"));
        free(js);
        assert(list_dir(many, out, 6) == 1 && !strcmp(out, "f000\n"));
        for (int i = 1000; i <= 1500; i++) {
            snprintf(f, sizeof(f), "%s/f%04d", many, i);
            int fd = open(f, O_CREAT | O_WRONLY, 0600);
            assert(fd >= 0);
            close(fd);
            if (i == 1499) assert(list_dir(many, out, sizeof(out)) == 0);
        }
        assert(list_dir(many, out, sizeof(out)) == 1);
        for (int i = 0; i <= 1500; i++) {
            snprintf(f, sizeof(f), "%s/f%03d", many, i);
            unlink(f);
        }
        assert(rmdir(many) == 0);
    }
    assert(rmdir(dir) == 0);
    puts("connector file reliability tests passed");
    return 0;
}
