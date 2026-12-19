/* Fuse connector: pairing credentials and the agent.conf file they live in. */
#include <fcntl.h>
#include <pwd.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/types.h>

#include <openssl/evp.h>

#include "agent.h"
#include "config.h"

char g_url[256] = {0};

char g_token[192] = {0};

char g_code[128] = {0};

char g_config[PATH_MAX] = {0};

int g_auto_update = 0;

static void trim(char *s) {
    size_t n = strlen(s);
    while (n && (s[n - 1] == '\n' || s[n - 1] == '\r' || s[n - 1] == ' ')) s[--n] = 0;
}

/* Appends (url, token) unless the token is already held; -1 if it does not fit. */
static int add_profile(struct profiles *ps, const char *url, const char *token) {
    for (int i = 0; i < ps->n; i++)
        if (strcmp(ps->p[i].token, token) == 0) return 0;
    if (ps->n == MAX_PROFILES || strlen(url) >= sizeof(ps->p[0].url) || strlen(token) >= sizeof(ps->p[0].token))
        return -1;
    snprintf(ps->p[ps->n].url, sizeof(ps->p[0].url), "%s", url);
    snprintf(ps->p[ps->n].token, sizeof(ps->p[0].token), "%s", token);
    ps->n++;
    return 0;
}

/* Profile 0 is url=/token= (what older connectors read), then each
 * "extra=<url> <token>" line in file order. 0, -1 on a failed read (ENOENT
 * only for a missing file), -2 when it holds more profiles than fit (the
 * first MAX_PROFILES load, but a rewrite would lose the rest). */
int config_read(const char *path, struct profiles *ps) {
    memset(ps, 0, sizeof(*ps));
    FILE *f = fopen(path, "re");
    if (!f) return -1;
    char token[sizeof(ps->p[0].token)] = {0};
    struct profile extra[MAX_PROFILES];
    int nextra = 0, over = 0, error = 0;
    char line[1024];
    while (fgets(line, sizeof(line), f)) {
        if (!strchr(line, '\n') && !feof(f)) {
            error = EOVERFLOW;
            break;
        }
        trim(line);
        if (!line[0] || line[0] == '#') continue;
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = 0;
        const char *k = line;
        char *v = eq + 1;
        if (strcmp(k, "url") == 0 || strcmp(k, "token") == 0) {
            int url = strcmp(k, "url") == 0;
            if (strlen(v) >= (url ? sizeof(ps->url) : sizeof(token))) {
                error = EOVERFLOW;
                break;
            }
            strcpy(url ? ps->url : token, v);
        } else if (strcmp(k, "auto_update") == 0) ps->auto_update = atoi(v);
        else if (strcmp(k, "extra") == 0) {
            char *sp = strchr(v, ' ');
            if (!sp || sp == v || !sp[1] || strchr(sp + 1, ' ')) continue;
            if ((size_t)(sp - v) >= sizeof(extra[0].url) || strlen(sp + 1) >= sizeof(extra[0].token)) {
                error = EOVERFLOW;
                break;
            }
            if (nextra == MAX_PROFILES) {
                over = 1;
                continue;
            }
            *sp = 0;
            snprintf(extra[nextra].url, sizeof(extra[0].url), "%s", v);
            snprintf(extra[nextra].token, sizeof(extra[0].token), "%s", sp + 1);
            nextra++;
        }
    }
    if (ferror(f)) error = errno ? errno : EIO;
    if (fclose(f) != 0 && !error) error = errno ? errno : EIO;
    if (error) {
        memset(ps, 0, sizeof(*ps));
        errno = error == ENOENT ? EIO : error;
        return -1;
    }
    if (token[0] && add_profile(ps, ps->url, token) != 0) over = 1;
    for (int i = 0; i < nextra; i++)
        if (add_profile(ps, extra[i].url, extra[i].token) != 0) over = 1;
    if (ps->n) memcpy(ps->url, ps->p[0].url, sizeof(ps->url));
    if (over) {
        errno = E2BIG;
        return -2;
    }
    return 0;
}

int load_config(const char *path, int cli) {
    struct profiles ps;
    if (config_read(path, &ps) == -1) return -1;
    if (!cli || !g_url[0]) snprintf(g_url, sizeof(g_url), "%s", ps.url);
    if (!cli) g_token[0] = 0;
    /* An explicit code or token starts a single session. Never mix a
     * stored credential with an unrelated command-line URL. */
    if (!g_code[0] && !g_token[0]) {
        for (int i = 0; i < ps.n; i++) {
            if (url_same(g_url, ps.p[i].url)) {
                snprintf(g_token, sizeof(g_token), "%s", ps.p[i].token);
                break;
            }
        }
    }
    g_auto_update = ps.auto_update;
    return 0;
}

static void mkdir_parent(const char *path) {
    char dir[PATH_MAX];
    if (snprintf(dir, sizeof(dir), "%s", path) >= (int)sizeof(dir)) return;
    char *slash = strrchr(dir, '/');
    if (slash) {
        *slash = 0;
        mkdir(dir, 0700);
    }
}

int config_write(const char *path, const struct profiles *ps) {
    /* Values are written as bare "k=v" lines: a newline in any would inject
     * extra config keys on the next load, and a space would break the
     * extra= split. */
    if (strpbrk(ps->url, "\r\n ")) return -1;
    for (int i = 0; i < ps->n; i++)
        if (strpbrk(ps->p[i].url, "\r\n ") || strpbrk(ps->p[i].token, "\r\n ")) return -1;
    char dir[PATH_MAX];
    if (snprintf(dir, sizeof(dir), "%s", path) >= (int)sizeof(dir)) return -1;
    char *slash = strrchr(dir, '/');
    if (slash) {
        *slash = 0;
        mkdir(dir, 0700);
    }
    /* Write a temp file and rename it over the config: this file holds the
     * only copy of the device tokens (the pairing code is already spent), so
     * a full disk or I/O error must leave the old file intact. Every write
     * error counts, including the final flush that fclose performs. Create
     * 0600 from the start: fopen("w") would use 0666&umask and only fchmod
     * afterwards, leaving a window where the token is readable. */
    char tmp[PATH_MAX];
    if (snprintf(tmp, sizeof(tmp), "%s.tmp", path) >= (int)sizeof(tmp)) return -1;
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (fd < 0) return -1;
    fchmod(fd, 0600);
    FILE *f = fdopen(fd, "w");
    if (!f) {
        close(fd);
        unlink(tmp);
        return -1;
    }
    fprintf(f, "url=%s\n", ps->n ? ps->p[0].url : ps->url);
    fprintf(f, "token=%s\n", ps->n ? ps->p[0].token : "");
    fprintf(f, "auto_update=%d\n", ps->auto_update);
    for (int i = 1; i < ps->n; i++) fprintf(f, "extra=%s %s\n", ps->p[i].url, ps->p[i].token);
    int bad = fflush(f) != 0 || ferror(f) || fsync(fileno(f)) != 0;
    if (fclose(f) != 0) bad = 1;
    if (bad || rename(tmp, path) != 0) {
        unlink(tmp);
        return -1;
    }
    if (slash) {
        int dfd = open(dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
        if (dfd >= 0) {
            fsync(dfd);
            close(dfd);
        }
    }
    return 0;
}

/* Every writer (install, a runtime pairing, a revoked drop, several
 * connector processes) re-reads the current file under this lock, so none
 * writes back a copy loaded earlier. Release is close(). */
static int config_lock(const char *path) {
    char lp[PATH_MAX];
    if (snprintf(lp, sizeof(lp), "%s.lock", path) >= (int)sizeof(lp)) return -1;
    mkdir_parent(path);
    int fd = open(lp, O_RDWR | O_CREAT | O_CLOEXEC, 0600);
    if (fd < 0) return -1;
    while (flock(fd, LOCK_EX) != 0) {
        if (errno != EINTR) {
            close(fd);
            return -1;
        }
    }
    return fd;
}

int config_update(const char *path, const char *url, const char *add, const char *const *drop, int ndrop,
                  int auto_update) {
    int lk = config_lock(path);
    if (lk < 0) return -1;
    struct profiles ps;
    int rc = config_read(path, &ps);
    if (rc != 0 && errno != ENOENT) {
        int saved = errno;
        close(lk);
        errno = saved;
        return -1;
    }
    for (int d = 0; d < ndrop; d++) {
        for (int i = 0; i < ps.n; i++) {
            if (strcmp(ps.p[i].token, drop[d]) != 0) continue;
            /* No profile left: url= keeps the last one's url. */
            if (ps.n == 1) memcpy(ps.url, ps.p[i].url, sizeof(ps.url));
            memmove(&ps.p[i], &ps.p[i + 1], (size_t)(ps.n - i - 1) * sizeof(ps.p[0]));
            ps.n--;
            break;
        }
    }
    if (add && add[0] && add_profile(&ps, url ? url : "", add) != 0) {
        close(lk);
        errno = E2BIG;
        return -1;
    }
    if (auto_update >= 0) ps.auto_update = auto_update;
    rc = config_write(path, &ps);
    int saved = errno;
    close(lk);
    errno = saved;
    return rc;
}

void profile_id(const char *token, char id[17]) {
    unsigned char md[EVP_MAX_MD_SIZE];
    unsigned int mdlen = 0;
    if (EVP_Digest(token, strlen(token), md, &mdlen, EVP_sha256(), NULL) != 1 || mdlen < 8) {
        id[0] = 0;
        return;
    }
    for (int i = 0; i < 8; i++) sprintf(id + i * 2, "%02x", md[i]);
}

int config_pick(const char *path, const char *id) {
    struct profiles ps;
    if (config_read(path, &ps) == -1) return -1;
    for (int i = 0; i < ps.n; i++) {
        char pid[17];
        profile_id(ps.p[i].token, pid);
        if (pid[0] && strcmp(pid, id) == 0) {
            snprintf(g_url, sizeof(g_url), "%s", ps.p[i].url);
            snprintf(g_token, sizeof(g_token), "%s", ps.p[i].token);
            g_auto_update = ps.auto_update;
            return 0;
        }
    }
    return -1;
}

static size_t url_len(const char *u) {
    size_t n = strlen(u);
    return n && u[n - 1] == '/' ? n - 1 : n;
}

int url_same(const char *a, const char *b) {
    size_t n = url_len(a);
    return n == url_len(b) && strncmp(a, b, n) == 0;
}

/* Prepare every parent before spending a one-shot pairing code. */
int prepare_user_dirs(const char *home) {
    static const struct { const char *name; mode_t mode; } dirs[] = {
        {".local", 0755}, {".local/bin", 0755}, {".config", 0700}, {".config/fuse-agent", 0700},
        {".config/systemd", 0755}, {".config/systemd/user", 0755},
    };
    char path[PATH_MAX];
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); i++) {
        if (snprintf(path, sizeof(path), "%s/%s", home, dirs[i].name) >= (int)sizeof(path)) {
            errno = ENAMETOOLONG;
            return -1;
        }
        if (mkdir(path, dirs[i].mode) == 0) continue;
        struct stat st;
        if (errno != EEXIST || stat(path, &st) != 0) return -1;
        if (!S_ISDIR(st.st_mode)) {
            errno = ENOTDIR;
            return -1;
        }
    }
    return 0;
}

void default_config_path(char *dst, size_t cap, int system_wide) {
    if (system_wide) {
        snprintf(dst, cap, "/etc/fuse-agent/agent.conf");
        return;
    }
    const char *home = getenv("HOME");
    if (!home) {
        struct passwd *pw = getpwuid(getuid());
        home = pw ? pw->pw_dir : ".";
    }
    snprintf(dst, cap, "%s/.config/fuse-agent/agent.conf", home);
}

/* A system unit starts the connector without HOME, and the commands it runs
 * inherit that (go, pip and git config fail). Fill it from the passwd entry;
 * never override one that is set. */
void ensure_home_env(void) {
    const char *home = getenv("HOME");
    if (home && home[0]) return;
    struct passwd *pw = getpwuid(getuid());
    if (pw && pw->pw_dir && pw->pw_dir[0]) setenv("HOME", pw->pw_dir, 1);
}

void hostname_user(char *host, size_t hcap, char *user, size_t ucap) {
    if (gethostname(host, hcap) != 0) strncpy(host, "machine", hcap - 1);
    host[hcap - 1] = 0;
    struct passwd *pw = getpwuid(getuid());
    strncpy(user, pw && pw->pw_name ? pw->pw_name : "user", ucap - 1);
    user[ucap - 1] = 0;
}

const char *arch_sku(void) {
#if defined(__aarch64__)
    return "linux-arm64";
#elif defined(__x86_64__) && !defined(__ILP32__)
    return "linux-amd64";
#else
    return "";
#endif
}
