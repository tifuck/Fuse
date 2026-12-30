/* Fuse connector: write-side filesystem ops (atomic writes, exact edits). */
#include <fcntl.h>
#include <openssl/evp.h>
#include <pthread.h>
#include <sys/random.h>
#include <sys/stat.h>
#include <sys/types.h>

#include "agent.h"
#include "edit.h"
#include "files.h"

static mode_t g_umask;
static pthread_once_t g_umask_once = PTHREAD_ONCE_INIT;

static void read_umask(void) {
    unsigned int um = 022;
    FILE *f = fopen("/proc/self/status", "re");
    if (f) {
        char line[256];
        while (fgets(line, sizeof(line), f)) {
            if (sscanf(line, "Umask:\t%o", &um) == 1) break;
        }
        fclose(f);
    }
    g_umask = (mode_t)(um & 0777);
}

/* The process umask without the umask(0)/umask(old) race (other threads may
 * be creating files): Linux reports it in /proc/self/status. The connector
 * never changes its umask, so it is read once. */
mode_t current_umask(void) {
    pthread_once(&g_umask_once, read_umask);
    return g_umask;
}

static int write_all_fd(int fd, const char *content, size_t n) {
    size_t done = 0;
    while (done < n) {
        ssize_t wrote = write(fd, content + done, n - done);
        if (wrote < 0 && errno == EINTR) continue;
        if (wrote <= 0) return -1;
        done += (size_t)wrote;
    }
    return 0;
}

/* The whole file, or NULL (unreadable, or no memory): a restore copy only. */
static char *read_all_fd(int fd, size_t *len) {
    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size < 0) return NULL;
    size_t want = (size_t)st.st_size, got = 0;
    char *buf = malloc(want ? want : 1);
    if (!buf) return NULL;
    while (got < want) {
        ssize_t r = read(fd, buf + got, want - got);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) {
            free(buf);
            return NULL;
        }
        got += (size_t)r;
    }
    *len = got;
    return buf;
}

int file_version_matches_at(int dfd, const char *name, const struct stat *expected) {
    if (!expected) return 1;
    struct stat st;
    if (fstatat(dfd, name, &st, AT_SYMLINK_NOFOLLOW) == 0 && st.st_dev == expected->st_dev &&
        st.st_ino == expected->st_ino && st.st_size == expected->st_size &&
        st.st_mtim.tv_sec == expected->st_mtim.tv_sec && st.st_mtim.tv_nsec == expected->st_mtim.tv_nsec &&
        st.st_ctim.tv_sec == expected->st_ctim.tv_sec && st.st_ctim.tv_nsec == expected->st_ctim.tv_nsec) return 1;
    errno = ESTALE;
    return 0;
}

/* Rewrite an existing regular file in place: same inode, so hard links,
 * owner, ACLs and xattrs are untouched. Not atomic; used only when a sibling
 * temp file would break a hard link or cannot be created at all. The new
 * bytes overwrite the old ones before the file is cut to length, and the old
 * bytes are kept so a failed write (ENOSPC, EIO) puts them back instead of
 * leaving the file truncated. A readable file whose copy cannot be taken is
 * not rewritten. */
static int write_in_place(int dfd, const char *name, const char *content, size_t n, const struct stat *expected) {
    char *orig = NULL;
    size_t olen = 0;
    int fd = openat(dfd, name, O_RDWR | O_NOFOLLOW | O_CLOEXEC);
    if (fd >= 0) {
        errno = 0;
        orig = read_all_fd(fd, &olen);
        if (!orig) {
            int e = errno ? errno : EIO;
            close(fd);
            errno = e;
            return -1;
        }
    } else {
        fd = openat(dfd, name, O_WRONLY | O_NOFOLLOW | O_CLOEXEC); /* write-only: no copy */
    }
    if (fd < 0) return -1;
    if (lseek(fd, 0, SEEK_SET) < 0 || !file_version_matches_at(dfd, name, expected)) {
        int e = errno;
        free(orig);
        close(fd);
        errno = e;
        return -1;
    }
    if (write_all_fd(fd, content, n) != 0 || ftruncate(fd, (off_t)n) != 0 || fsync(fd) != 0) {
        int e = errno;
        int restored = orig && lseek(fd, 0, SEEK_SET) == 0 && write_all_fd(fd, orig, olen) == 0 &&
                       ftruncate(fd, (off_t)olen) == 0 && fsync(fd) == 0;
        free(orig);
        close(fd);
        errno = e;
        /* -2: the old bytes are not back (no copy, or the restore failed), so
         * the file may hold part of each; the caller must say so. */
        return restored ? -1 : -2;
    }
    free(orig);
    return close(fd);
}

/* mkdir -p for a new file's parent; the umask applies as for any mkdir. */
static int mkdir_parents(const char *dir) {
    char buf[PATH_MAX];
    size_t n = strlen(dir);
    if (n == 0 || n >= sizeof(buf)) return -1;
    memcpy(buf, dir, n + 1);
    for (size_t i = 1; i <= n; i++) {
        if (buf[i] != '/' && buf[i] != 0) continue;
        char saved = buf[i];
        buf[i] = 0;
        if (mkdir(buf, 0777) != 0 && errno != EEXIST) return -1;
        buf[i] = saved;
    }
    return 0;
}

/* mkstemp in an open directory: a fresh .fuse-XXXXXX created O_EXCL there. */
static int temp_at(int dfd, char *name, size_t cap) {
    static const char set[] = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
    for (int tries = 0; tries < 100; tries++) {
        unsigned char r[6];
        if (getrandom(r, sizeof(r), 0) != (ssize_t)sizeof(r)) return -1;
        snprintf(name, cap, ".fuse-%c%c%c%c%c%c", set[r[0] % 62], set[r[1] % 62], set[r[2] % 62],
                 set[r[3] % 62], set[r[4] % 62], set[r[5] % 62]);
        int fd = openat(dfd, name, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
        if (fd >= 0 || errno != EEXIST) return fd;
    }
    return -1;
}

int write_file_atomic_info(const char *path, const char *content, long max, const struct stat *expected, off_t *old_size) {
    if (content && (long)strlen(content) > max) { errno = EFBIG; return -1; }
    char expanded[PATH_MAX];
    if (expand_home(path, expanded, sizeof(expanded)) != 0) return -1;
    path = expanded;
    char tmp[32];
    char dir[PATH_MAX];
    const char *slash = strrchr(path, '/');
    const char *base = slash ? slash + 1 : path;
    if (!base[0]) {
        errno = EINVAL;
        return -1;
    }
    if (slash) {
        size_t n = (size_t)(slash - path);
        if (n >= sizeof(dir)) return -1;
        memcpy(dir, path, n);
        dir[n] = 0;
        if (n == 0) strcpy(dir, "/");
    } else {
        strcpy(dir, ".");
    }
    size_t n = content ? strlen(content) : 0;
    struct stat st;
    int exists = 0;
    /* New files get what any editor would create (0666 minus the umask), not
     * mkstemp's 0600 that other service users cannot read. */
    mode_t mode = 0666 & ~current_umask();
    if (!expected && lstat(path, &st) != 0) {
        if (errno != ENOENT || mkdir_parents(dir) != 0) return -1;
    }
    /* Everything below goes through this one open of the parent: the check,
     * the temp file and the rename all act on the same directory, so a
     * component swapped for a symlink meanwhile (another user's folder under
     * a root connector) cannot redirect the write. */
    int dfd = open(dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dfd < 0) return -1;
    int rc = -1;
    if (!file_version_matches_at(dfd, base, expected)) goto out;
    if (fstatat(dfd, base, &st, AT_SYMLINK_NOFOLLOW) == 0) {
        if (!S_ISREG(st.st_mode)) {
            close(dfd);
            errno = EINVAL;
            return -1;
        }
        exists = 1;
        mode = st.st_mode & 0777;
        /* A rename would split a hard-linked file into two copies. */
        if (st.st_nlink > 1) {
            rc = write_in_place(dfd, base, content ? content : "", n, expected);
            goto out;
        }
    } else if (errno != ENOENT) {
        goto out;
    }
    int fd = temp_at(dfd, tmp, sizeof(tmp));
    if (fd < 0) {
        /* Directory not writable but the file is: edit the file itself. */
        if (exists && (errno == EACCES || errno == EPERM))
            rc = write_in_place(dfd, base, content ? content : "", n, expected);
        goto out;
    }
    if (fchmod(fd, mode) != 0) {
        close(fd);
        unlinkat(dfd, tmp, 0);
        goto out;
    }
    /* Keep the original owner where permitted (e.g. root editing a user's
     * file); an unprivileged connector cannot, and that is not an error. */
    if (exists && (st.st_uid != geteuid() || st.st_gid != getegid()))
        if (fchown(fd, st.st_uid, st.st_gid) != 0) { /* not permitted: keep ours */ }
    if (write_all_fd(fd, content ? content : "", n) != 0 || fsync(fd) != 0) {
        close(fd);
        unlinkat(dfd, tmp, 0);
        goto out;
    }
    if (close(fd) != 0) {
        unlinkat(dfd, tmp, 0);
        goto out;
    }
    if (!file_version_matches_at(dfd, base, expected) || renameat(dfd, tmp, dfd, base) != 0) {
        int saved = errno;
        unlinkat(dfd, tmp, 0);
        errno = saved;
        goto out;
    }
    /* Make the rename itself durable: fsync the parent directory. */
    (void)fsync(dfd);
    rc = 0;
out:;
    if (!rc && old_size) *old_size = exists ? st.st_size : -1;
    int e = errno;
    close(dfd);
    errno = e;
    return rc;
}

int write_file_atomic_limit(const char *path, const char *content, long max, const struct stat *expected) {
    return write_file_atomic_info(path, content, max, expected, NULL);
}

int write_file_atomic(const char *path, const char *content) {
    return write_file_atomic_limit(path, content, WRITE_FILE_MAX, NULL);
}

int load_whole(const char *path, char **buf, size_t *len, struct stat *version, const char *expected_sha256) {
    char expanded[PATH_MAX];
    if (expand_home(path, expanded, sizeof(expanded)) != 0) return -1;
    path = expanded;
    /* Non-blocking open + regular-file check: a FIFO must not hang a worker. */
    int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) return -1;
    struct stat st;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
        close(fd);
        errno = EINVAL;
        return -1;
    }
    FILE *f = fdopen(fd, "rb");
    if (!f) {
        close(fd);
        return -1;
    }
    if (fseek(f, 0, SEEK_END) != 0) {
        fclose(f);
        return -1;
    }
    long sz = ftell(f);
    if (sz < 0 || sz > EDIT_FILE_MAX) {
        fclose(f);
        /* Callers translate errno into the actual cause; a bare failure
         * sends the model into a blind retry loop. */
        errno = sz > 0 ? EFBIG : EIO;
        return -1;
    }
    rewind(f);
    char *p = malloc((size_t)sz + 1);
    if (!p) {
        fclose(f);
        return -1;
    }
    if (sz && fread(p, 1, (size_t)sz, f) != (size_t)sz) {
        free(p);
        fclose(f);
        return -1;
    }
    p[sz] = 0;
    int error = fgetc(f) != EOF ? EAGAIN : ferror(f) ? EIO : memchr(p, 0, (size_t)sz) ? EINVAL : 0;
    if (error) {
        free(p);
        fclose(f);
        errno = error;
        return -1;
    }
    fclose(f);
    if (expected_sha256) {
        unsigned char digest[EVP_MAX_MD_SIZE];
        unsigned int n;
        char hex[65];
        if (EVP_Digest(p, (size_t)sz, digest, &n, EVP_sha256(), NULL) != 1 || n != 32) {
            free(p);
            errno = EIO;
            return -1;
        }
        for (unsigned int i = 0; i < n; i++) snprintf(hex + i * 2, 3, "%02x", digest[i]);
        if (strcmp(hex, expected_sha256) != 0) {
            free(p);
            errno = ESTALE;
            return -1;
        }
    }
    if (version) *version = st;
    *buf = p;
    *len = (size_t)sz;
    return 0;
}

/* Expand LF to CRLF in a NUL-terminated string (edit-argument repair for
 * CRLF files; read_file output hides carriage returns). NULL on OOM. */
char *crlf_expand(const char *s, size_t n) {
    size_t nl = 0;
    for (size_t i = 0; i < n; i++)
        if (s[i] == '\n') nl++;
    char *out = malloc(n + nl + 1);
    if (!out) return NULL;
    char *w = out;
    for (size_t i = 0; i < n; i++) {
        if (s[i] == '\n' && (i == 0 || s[i - 1] != '\r')) *w++ = '\r';
        *w++ = s[i];
    }
    *w = 0;
    return out;
}

/* Length of old matched at p, each '\n' in old taking LF or CRLF; 0 if none. */
static size_t eol_match(const char *p, const char *end, const char *old) {
    const char *s = p;
    for (; *old; old++) {
        if (*old == '\n' && end - s >= 2 && s[0] == '\r' && s[1] == '\n') s += 2;
        else if (s < end && *s == *old) s++;
        else return 0;
    }
    return (size_t)(s - p);
}

/* Next match at or after p (length in *m), or NULL. k = old's first-line length. */
static const char *next_match(const char *p, const char *end, const char *old, size_t k, size_t *m) {
    while (p < end) {
        const char *c = k ? memmem(p, (size_t)(end - p), old, k) : p + strcspn(p, "\r\n");
        if (!c || c >= end) return NULL;
        if ((*m = eol_match(c, end, old))) return c;
        p = c + 1;
    }
    return NULL;
}

/* Whether a match ends its lines with CRLF: its own ending when it spans
 * lines, else that of the line it sits on (CRLF on a final line). */
static int match_crlf(const char *hit, size_t m, const char *end) {
    if (memchr(hit, '\n', m)) return memmem(hit, m, "\r\n", 2) != NULL;
    const char *nl = memchr(hit + m, '\n', (size_t)(end - hit - m));
    return !nl || nl[-1] == '\r';
}

/* Apply one exact replacement to a NUL-terminated heap buffer, replacing it
 * on success. LF-only old/new against a text with CRLF (or mixed) endings
 * match either ending, and new takes the matched region's (read_file hides
 * carriage returns) — deterministic, never fuzzy. */
int apply_edit(char **bufp, size_t *lenp, const char *old, const char *newv, int all,
                      long *reps_out, char *why, size_t whylen) {
    char *buf = *bufp;
    size_t len = *lenp;
    if (!old || !old[0]) {
        snprintf(why, whylen, "old_string required");
        return -1;
    }
    if (strcmp(old, newv) == 0) {
        snprintf(why, whylen, "old_string and new_string are identical");
        return -1;
    }
    const char *end = buf + len;
    size_t oldn = strlen(old), newn = strlen(newv);
    int eol = memmem(buf, len, "\r\n", 2) && !strchr(old, '\r') && !strchr(newv, '\r');
    size_t k = eol ? strcspn(old, "\n") : oldn;
    char *new_crlf = eol ? crlf_expand(newv, newn) : NULL;
    if (eol && !new_crlf) {
        snprintf(why, whylen, "out of memory");
        return -1;
    }
    size_t crlfn = new_crlf ? strlen(new_crlf) : newn;
    long count = 0, final = (long)len;
    size_t m = oldn;
    const char *first = NULL;
    for (const char *p = buf; (p = eol ? next_match(p, end, old, k, &m) : strstr(p, old)); p += m) {
        if (!first) first = p;
        count++;
        if (count == 1 || all) final += (long)(eol && match_crlf(p, m, end) ? crlfn : newn) - (long)m;
    }
    /* Overlapping occurrences (`aa` in `aaa`) are ambiguous too. */
    if (count == 1 && !all) {
        /* A leading LF matched at a CRLF must not match its LF again. */
        const char *next = first + (eol && *first == '\r' ? 2 : 1);
        if (eol ? next_match(next, end, old, k, &m) : strstr(next, old)) count = 2;
    }
    if (count == 0) {
        free(new_crlf);
        snprintf(why, whylen, "old_string not found");
        return -1;
    }
    if (count > 1 && !all) {
        free(new_crlf);
        snprintf(why, whylen, "old_string is not unique (%ld occurrences)", count);
        return -1;
    }
    long reps = all ? count : 1;
    if (final > EDIT_FILE_MAX) {
        free(new_crlf);
        snprintf(why, whylen,
                 "replacement too large (maximum %ld bytes); apply the change with run_terminal_command",
                 EDIT_FILE_MAX);
        return -1;
    }
    char *nb = malloc((size_t)final + 1);
    if (!nb) {
        free(new_crlf);
        snprintf(why, whylen, "out of memory");
        return -1;
    }
    char *w = nb;
    const char *r = buf;
    for (long left = reps; left; left--) {
        const char *hit = eol ? next_match(r, end, old, k, &m) : strstr(r, old);
        if (!hit) break;
        int crlf = eol && match_crlf(hit, m, end);
        size_t pre = (size_t)(hit - r);
        memcpy(w, r, pre);
        w += pre;
        memcpy(w, crlf ? new_crlf : newv, crlf ? crlfn : newn);
        w += crlf ? crlfn : newn;
        r = hit + m;
    }
    strcpy(w, r);
    free(new_crlf);
    free(buf);
    *bufp = nb;
    *lenp = strlen(nb);
    *reps_out = reps;
    return 0;
}
