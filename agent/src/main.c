/* Fuse connector: CLI entry, systemd install/uninstall. */
#include <fcntl.h>
#include <signal.h>
#include <poll.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>

#include <openssl/ssl.h>

#include "agent.h"
#include "config.h"
#include "jobs.h"
#include "lifecycle.h"
#include "net.h"
#include "session.h"
#include "update.h"

static int write_unit(int system_wide, const char *bin, const char *cfg) {
    /* bin and cfg are interpolated into a systemd unit: quotes or newlines
     * (from HOME or --config) would inject extra directives. */
    if (strpbrk(bin, "\"\n\r") || strpbrk(cfg, "\"\n\r")) return -1;
    char path[PATH_MAX];
    if (system_wide) snprintf(path, sizeof(path), "/etc/systemd/system/fuse-agent.service");
    else {
        const char *home = getenv("HOME");
        if (!home) return -1;
        snprintf(path, sizeof(path), "%s/.config/systemd/user/fuse-agent.service", home);
        char dir[PATH_MAX];
        snprintf(dir, sizeof(dir), "%s/.config/systemd/user", home);
        mkdir(dir, 0755);
    }
    FILE *f = fopen(path, "w");
    if (!f) return -1;
    int wrote;
    if (system_wide) {
        wrote = fprintf(f,
                "[Unit]\n"
                "Description=Fuse connector\n"
                "After=network-online.target\n"
                "Wants=network-online.target\n"
                "\n"
                "[Service]\n"
                "Type=simple\n"
                "ExecStart=\"%s\" run --config \"%s\"\n"
                "Restart=always\n"
                "RestartSec=3\n"
                "# Stopping or restarting the connector leaves processes a job\n"
                "# detached (nohup, setsid) running.\n"
                "KillMode=process\n"
                "# NoNewPrivileges blocks setuid/file-capability helpers (sudo,\n"
                "# setuid ping) inside agent jobs, by design. Do not remove lightly.\n"
                "NoNewPrivileges=true\n"
                "\n"
                "[Install]\n"
                "WantedBy=multi-user.target\n",
                bin, cfg);
    } else {
        /* User systemd has no network-online.target; After= on it is a no-op.
           Resume reconnect is in-process (logind, default route, ping timeout). */
        wrote = fprintf(f,
                "[Unit]\n"
                "Description=Fuse connector\n"
                "# User systemd has no network-online.target. After sleep the process\n"
                "# reconnects itself (logind PrepareForSleep, default-route watch, ping).\n"
                "# Optional root hook: /usr/lib/systemd/system-sleep/fuse-agent (SIGUSR1).\n"
                "\n"
                "[Service]\n"
                "Type=simple\n"
                "ExecStart=\"%s\" run --config \"%s\"\n"
                "Restart=always\n"
                "RestartSec=3\n"
                "# Stopping or restarting the connector leaves processes a job\n"
                "# detached (nohup, setsid) running.\n"
                "KillMode=process\n"
                "# NoNewPrivileges blocks setuid/file-capability helpers (sudo,\n"
                "# setuid ping) inside agent jobs, by design. Do not remove lightly.\n"
                "NoNewPrivileges=true\n"
                "\n"
                "[Install]\n"
                "WantedBy=default.target\n",
                bin, cfg);
    }
    /* A full disk cuts the unit short; enabling it then fails later and
     * less clearly than refusing here. fclose flushes, so check it too. */
    if (fclose(f) != 0 || wrote < 0) return -1;
    return 0;
}

#define SLEEP_DIR "/usr/lib/systemd/system-sleep/"
#define SLEEP_HOOK SLEEP_DIR "fuse-agent"

static int write_sleep_hook(void) {
    char tmp[] = SLEEP_DIR ".fuse-agent.XXXXXX";
    int fd = mkostemp(tmp, O_CLOEXEC);
    if (fd < 0) return -1;
    FILE *f = fdopen(fd, "w");
    if (!f) {
        close(fd);
        unlink(tmp);
        return -1;
    }
    fputs("#!/bin/sh\n"
          "# Poke fuse-agent after resume so half-open sockets are dropped.\n"
          "# In-process reconnect (logind / default route / ping) is the real fix;\n"
          "# this hook is belt-and-suspenders. SIGUSR1 keeps the same PID.\n"
          "[ \"$1\" = post ] || exit 0\n"
          "poke() {\n"
          "  systemctl \"$@\" kill --kill-whom=main -s USR1 fuse-agent.service ||\n"
          "    systemctl \"$@\" kill --kill-who=main -s USR1 fuse-agent.service\n"
          "} >/dev/null 2>&1\n"
          "poke || true\n"
          "if command -v loginctl >/dev/null 2>&1; then\n"
          "  loginctl list-users --no-legend 2>/dev/null | while read -r uid user rest; do\n"
          "    [ -n \"$uid\" ] || continue\n"
          "    [ -S \"/run/user/$uid/systemd/private\" ] || continue\n"
          "    poke --user -M \"${user}@\" || true\n"
          "  done\n"
          "fi\n"
          "exit 0\n",
          f);
    int wrote = !ferror(f) && fflush(f) == 0 && fchmod(fd, 0755) == 0;
    if (fclose(f) != 0 || !wrote || rename(tmp, SLEEP_HOOK) != 0) {
        unlink(tmp);
        return -1;
    }
    return 0;
}

/* Temp file + rename: writing the installed path in place failed (ETXTBSY)
 * or truncated a live binary when reinstalling over a running connector. */
static int copy_self(const char *dest) {
    char self[PATH_MAX], tmp[PATH_MAX];
    ssize_t n = readlink("/proc/self/exe", self, sizeof(self) - 1);
    if (n < 0) return -1;
    self[n] = 0;
    if (snprintf(tmp, sizeof(tmp), "%s.new.XXXXXX", dest) >= (int)sizeof(tmp)) return -1;
    FILE *in = fopen(self, "rb");
    int ofd = in ? mkostemp(tmp, O_CLOEXEC) : -1;
    FILE *out = ofd >= 0 ? fdopen(ofd, "wb") : NULL;
    if (!out) {
        if (in) fclose(in);
        if (ofd >= 0) {
            close(ofd);
            unlink(tmp);
        }
        return -1;
    }
    char buf[8192];
    size_t k;
    int bad = 0;
    while (!bad && (k = fread(buf, 1, sizeof(buf), in)) > 0)
        if (fwrite(buf, 1, k, out) != k) bad = 1;
    bad |= ferror(in) || fflush(out) != 0 || fsync(ofd) != 0 || fchmod(ofd, 0755) != 0;
    fclose(in);
    if (fclose(out) != 0) bad = 1;
    if (bad || rename(tmp, dest) != 0) {
        unlink(tmp);
        return -1;
    }
    return 0;
}

static int install_service(void) {
    int root = (geteuid() == 0);
    if (root) {
        fprintf(stderr,
                "fuse-agent: installing as root; the paired Fuse account will be able "
                "to run commands as root on this machine. Prefer an unprivileged user "
                "if the workload allows it.\n");
    }
    char bindir[PATH_MAX], bin[PATH_MAX];
    if (root) {
        mkdir("/usr/local/bin", 0755);
        mkdir("/etc/fuse-agent", 0700);
        snprintf(bin, sizeof(bin), "%s", "/usr/local/bin/fuse-agent");
    } else {
        const char *home = getenv("HOME");
        if (!home) die("HOME is not set");
        /* A fresh account may have neither ~/.local nor ~/.config yet. */
        char parent[PATH_MAX];
        if (snprintf(parent, sizeof(parent), "%s/.local", home) >= (int)sizeof(parent)) die("path too long");
        if (mkdir(parent, 0755) != 0 && errno != EEXIST) die("could not create %s", parent);
        if (snprintf(bindir, sizeof(bindir), "%s/.local/bin", home) >= (int)sizeof(bindir)) die("path too long");
        if (mkdir(bindir, 0755) != 0 && errno != EEXIST) die("could not create %s", bindir);
        if (snprintf(parent, sizeof(parent), "%s/.config", home) >= (int)sizeof(parent)) die("path too long");
        if (mkdir(parent, 0700) != 0 && errno != EEXIST) die("could not create %s", parent);
        char cfgdir[PATH_MAX];
        if (snprintf(cfgdir, sizeof(cfgdir), "%s/.config/fuse-agent", home) >= (int)sizeof(cfgdir)) die("path too long");
        if (mkdir(cfgdir, 0700) != 0 && errno != EEXIST) die("could not create %s", cfgdir);
        if (snprintf(bin, sizeof(bin), "%s/fuse-agent", bindir) >= (int)sizeof(bin)) die("path too long");
    }
    if (copy_self(bin) != 0) die("could not install binary to %s", bin);
    default_config_path(g_config, sizeof(g_config), root);
    g_auto_update = 1;
    if (g_code[0] || !g_token[0]) pair_once();
    else if (config_update(g_config, NULL, NULL, NULL, 0, 1) != 0) die("could not write %s", g_config);
    if (write_unit(root, bin, g_config) != 0) die("could not write systemd unit");
    if (root && write_sleep_hook() != 0)
        fprintf(stderr, "fuse-agent: could not write /usr/lib/systemd/system-sleep/fuse-agent\n");
    /* restart, not enable --now: a connector already running must pick up
     * the profile just added (its running jobs end). */
    char cmd[640];
    if (root) {
        snprintf(cmd, sizeof(cmd),
                 "systemctl daemon-reload && systemctl enable fuse-agent && systemctl restart fuse-agent");
    } else {
        snprintf(cmd, sizeof(cmd),
                 "systemctl --user daemon-reload && systemctl --user enable fuse-agent && "
                 "systemctl --user restart fuse-agent");
    }
    int st = system(cmd);
    if (st != 0) die("systemd enable failed (is systemd running?)");
    /* Linger is optional (boot start without a login); its failure must not
     * mask whether the service itself started. */
    if (!root)
        (void)!system("command -v loginctl >/dev/null && loginctl enable-linger \"$(id -un)\" >/dev/null 2>&1");
    fprintf(stderr, "fuse-agent: installed and started (%s)\n", root ? "system" : "user");
    return 0;
}

static int uninstall_service(void) {
    int root = (geteuid() == 0);
    char cfg[PATH_MAX];
    default_config_path(cfg, sizeof(cfg), root);
    if (root) {
        (void)!system("systemctl disable --now fuse-agent >/dev/null 2>&1");
        (void)!system("systemctl daemon-reload >/dev/null 2>&1");
        unlink("/etc/systemd/system/fuse-agent.service");
        unlink("/usr/local/bin/fuse-agent");
        unlink("/usr/lib/systemd/system-sleep/fuse-agent");
    } else {
        (void)!system("systemctl --user disable --now fuse-agent >/dev/null 2>&1");
        (void)!system("systemctl --user daemon-reload >/dev/null 2>&1");
        const char *home = getenv("HOME");
        if (home) {
            char p[PATH_MAX];
            if (snprintf(p, sizeof(p), "%s/.config/systemd/user/fuse-agent.service", home) < (int)sizeof(p))
                unlink(p);
            if (snprintf(p, sizeof(p), "%s/.local/bin/fuse-agent", home) < (int)sizeof(p)) unlink(p);
        }
    }
    /* Remove the credential last so the service is gone before the token is. */
    unlink(cfg);
    char lock[PATH_MAX];
    if (snprintf(lock, sizeof(lock), "%s.lock", cfg) < (int)sizeof(lock)) unlink(lock);
    if (root) rmdir("/etc/fuse-agent");
    else {
        const char *home = getenv("HOME");
        if (home) {
            char p[PATH_MAX];
            if (snprintf(p, sizeof(p), "%s/.config/fuse-agent", home) < (int)sizeof(p)) rmdir(p);
        }
    }
    fprintf(stderr,
            "fuse-agent: uninstalled (service, binary and credentials removed)\n"
            "fuse-agent: also remove this machine in the Fuse dashboard to revoke its token\n");
    return 0;
}

/* Names the profile a worker process serves (profile_id: not a secret). */
#define PROFILE_ENV "FUSE_AGENT_PROFILE"
#define WORKER_RESTART_MS 5000

/* Several profiles: one worker process per profile, each this binary with
 * the same argv and PROFILE_ENV set, running the single-profile session.
 * shortcut: the session code keeps one account in process globals (url,
 * token, jobs, live socket), so a process per profile isolates them without
 * a rewrite; profiles change only at install, which restarts the service.
 * The supervisor itself never self-updates: each worker updates and re-execs
 * on its own when its own session is idle; the supervisor runs its start
 * build until the service restarts. */
static int supervise(char **argv, const struct profiles *ps) {
    char self[PATH_MAX];
    ssize_t k = readlink("/proc/self/exe", self, sizeof(self) - 1);
    if (k < 0) die("cannot locate the running binary");
    self[k] = 0;
    struct {
        char id[17];
        pid_t pid;
        int gone;
        int64_t start_at;
    } w[MAX_PROFILES];
    int n = 0;
    for (int i = 0; i < ps->n; i++) {
        profile_id(ps->p[i].token, w[n].id);
        if (!w[n].id[0]) continue;
        w[n].pid = 0;
        w[n].gone = 0;
        w[n].start_at = 0;
        n++;
    }
    fprintf(stderr, "fuse-agent: serving %d Fuse accounts\n", n);
    while (!g_stop_main) {
        int live = 0;
        for (int i = 0; i < n; i++) {
            if (w[i].gone) continue;
            live++;
            if (w[i].pid > 0 || now_mono_ms() < w[i].start_at) continue;
            pid_t pid = fork();
            if (pid == 0) {
                signal(SIGTERM, SIG_DFL);
                signal(SIGINT, SIG_DFL);
                signal(SIGUSR1, SIG_DFL);
                setenv(PROFILE_ENV, w[i].id, 1);
                execv(self, argv);
                _exit(127);
            }
            if (pid < 0) w[i].start_at = now_mono_ms() + WORKER_RESTART_MS;
            else w[i].pid = pid;
        }
        if (!live) {
            idle_until_stopped();
            break;
        }
        struct pollfd p[2] = {{g_main_stop_rd, POLLIN, 0}, {g_wake_rd, POLLIN, 0}};
        if (poll(p, 2, 1000) > 0) {
            if (p[0].revents & POLLIN) record_main_stop();
            if (p[1].revents & POLLIN) consume_wake();
        }
        /* The sleep hook signals only the main process; forward SIGUSR1
         * to the account workers so they drop half-open sockets. */
        if (wake_take() == WAKE_RESUME)
            for (int i = 0; i < n; i++)
                if (w[i].pid > 0) kill(w[i].pid, SIGUSR1);
        int st;
        pid_t pid;
        while ((pid = waitpid(-1, &st, WNOHANG)) > 0) {
            for (int i = 0; i < n; i++) {
                if (w[i].pid != pid) continue;
                w[i].pid = 0;
                if (WIFEXITED(st) && WEXITSTATUS(st) == EXIT_REVOKED) {
                    w[i].gone = 1;
                } else if (!g_stop_main) {
                    fprintf(stderr, "fuse-agent: account worker %s exited (status %d); restarting\n", w[i].id, st);
                    w[i].start_at = now_mono_ms() + WORKER_RESTART_MS;
                }
            }
        }
    }
    /* Stop: each worker ends its own jobs, as a single connector would. */
    for (int i = 0; i < n; i++)
        if (w[i].pid > 0) kill(w[i].pid, SIGTERM);
    for (int i = 0; i < n; i++)
        if (w[i].pid > 0)
            while (waitpid(w[i].pid, NULL, 0) < 0 && errno == EINTR) {
            }
    return 0;
}

static void usage(void) {
    fprintf(stderr,
            "fuse-agent %s\n"
            "  run     [--url URL] [--code CODE] [--token TOK] [--config FILE]\n"
            "  install [--url URL] [--code CODE]\n"
            "  uninstall\n"
            "  update\n",
            FUSE_AGENT_VERSION);
}

int main(int argc, char **argv) {
    ensure_home_env(); /* before any thread: setenv is not thread-safe */
    update_remember_self();
    srand((unsigned)(time(NULL) ^ getpid()));
    setvbuf(stderr, NULL, _IOLBF, 0);
    /* No openssl.cnf: the static build's OPENSSLDIR is a writable /tmp path,
     * and a planted config could load any provider into this process. */
    OPENSSL_init_ssl(OPENSSL_INIT_NO_LOAD_CONFIG | OPENSSL_INIT_LOAD_SSL_STRINGS | OPENSSL_INIT_LOAD_CRYPTO_STRINGS,
                     NULL);
    const char *cmd = "run";
    int i = 1;
    if (i < argc && argv[i][0] != '-') cmd = argv[i++];
    for (; i < argc; i++) {
        if (strcmp(argv[i], "--url") == 0 && i + 1 < argc) strncpy(g_url, argv[++i], sizeof(g_url) - 1);
        else if (strcmp(argv[i], "--code") == 0 && i + 1 < argc) strncpy(g_code, argv[++i], sizeof(g_code) - 1);
        else if (strcmp(argv[i], "--token") == 0 && i + 1 < argc) strncpy(g_token, argv[++i], sizeof(g_token) - 1);
        else if (strcmp(argv[i], "--config") == 0 && i + 1 < argc) strncpy(g_config, argv[++i], sizeof(g_config) - 1);
        else if (strcmp(argv[i], "--foreground") == 0 || strcmp(argv[i], "--once") == 0) { /* run stays foreground */ }
        else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            usage();
            return 0;
        } else if (strncmp(argv[i], "fuse_", 5) == 0) {
            strncpy(g_code, argv[i], sizeof(g_code) - 1);
        } else {
            die("unknown argument: %s", argv[i]);
        }
    }
    signal(SIGPIPE, SIG_IGN);
    init_signal_pipes();
    signal(SIGTERM, on_sig);
    signal(SIGINT, on_sig);
    signal(SIGUSR1, on_usr1);
    if (!g_config[0]) default_config_path(g_config, sizeof(g_config), geteuid() == 0);
    if (strcmp(cmd, "install") == 0) {
        /* Load an existing config so a re-install over a paired machine
         * reuses its token instead of demanding a fresh pairing code. */
        char cli_url[sizeof(g_url)];
        snprintf(cli_url, sizeof(cli_url), "%s", g_url);
        load_config(g_config);
        /* --url names the server to pair with; the config may hold others. */
        if (cli_url[0]) snprintf(g_url, sizeof(g_url), "%s", cli_url);
        if (!g_url[0]) die("install requires --url");
        return install_service();
    }
    if (strcmp(cmd, "uninstall") == 0) return uninstall_service();
    int cli_cred = g_code[0] || g_token[0];
    int have_file = g_config[0] && load_config(g_config) == 0;
    if (strcmp(cmd, "update") == 0) {
        g_auto_update = 1;
        /* A manual update stages the verified binary and never execs a
         * second daemon or disturbs the running one. */
        return maybe_update(UPDATE_MANUAL);
    }
    if (strcmp(cmd, "run") != 0) {
        usage();
        return 1;
    }
    /* --code/--token on the command line: one session, as before profiles. */
    const char *profile = cli_cred ? NULL : getenv(PROFILE_ENV);
    if (profile && !profile[0]) profile = NULL;
    /* Auto-update replaces only the binary. Refresh an existing root hook
     * on startup, including after a profile worker updates itself. */
    if (geteuid() == 0 && access(SLEEP_HOOK, F_OK) == 0 && write_sleep_hook() != 0)
        fprintf(stderr, "fuse-agent: could not refresh " SLEEP_HOOK "\n");
    if (profile) {
        /* Its profile left the config (revoked, reinstalled): nothing to serve. */
        if (config_pick(g_config, profile) != 0) return EXIT_REVOKED;
    } else if (!cli_cred && have_file) {
        struct profiles ps;
        config_read(g_config, &ps);
        if (ps.n > 1) return supervise(argv, &ps);
    }
    if (!g_url[0]) die("missing --url or config url");
    if (!g_token[0] && !g_code[0]) {
        if (!have_file) die("missing --code/--token");
        idle_until_stopped();
        return 0;
    }
    int rc = session_loop();
    /* KillMode=process leaves the unit's processes alone on stop: end the
     * jobs still running, as a cancel would (their process groups). What a
     * job detached into its own session (setsid) keeps running. */
    pthread_mutex_lock(&g_job_mu);
    for (int k = 0; k < MAX_JOBS; k++)
        if (g_jobs[k].pid > 0) kill(-g_jobs[k].pid, SIGKILL);
    pthread_mutex_unlock(&g_job_mu);
    if (rc == EXIT_REVOKED && !profile) {
        idle_until_stopped();
        return 0;
    }
    return rc;
}
