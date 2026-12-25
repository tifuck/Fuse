/* Fuse connector: the connect/hello/session loop and one-shot pairing. */
#include <poll.h>
#include <sys/random.h>

#include <openssl/ssl.h>

#include "agent.h"
#include "config.h"
#include "jobs.h"
#include "lifecycle.h"
#include "net.h"
#include "outq.h"
#include "pty.h"
#include "reconnect.h"
#include "session.h"
#include "stats.h"
#include "update.h"
#include "xfer.h"

/* The live session socket, for the update exec veto below. */
static struct tls *s_live_tls = NULL;

/* update_exec_veto: jobs queued or running, or frames waiting unread on the
 * live socket (the server sent work while the update was downloading). An
 * execv now would drop that work. */
static int work_waiting(void) {
    if (!agent_idle()) return 1;
    struct tls *t = s_live_tls;
    if (!t) return 0;
    if (t->pb_off < t->pb_len || (t->ssl && SSL_pending(t->ssl) > 0)) return 1;
    struct pollfd p = {t->fd, POLLIN, 0};
    return poll(&p, 1, 0) > 0 && (p.revents & POLLIN);
}

/* Server-supplied strings go to stderr (journal): keep them one line and
 * free of control bytes so a crafted error cannot inject log lines or
 * terminal escape sequences. */
static void sanitize_log(char *s) {
    for (; *s; s++) {
        unsigned char c = (unsigned char)*s;
        if (c < 0x20 || c == 0x7f) *s = '?';
    }
}

/* hello_err replies in a row that said this token matches no machine. */
int revoked_streak(int streak, cJSON *reply) {
    if (strcmp(json_cstr(reply, "t", ""), "hello_ok") != 0 && strcmp(json_cstr(reply, "code", ""), "auth") == 0 &&
        json_bool(reply, "revoked"))
        return streak + 1;
    return 0;
}

static void wait_interruptible_ms(int ms) {
    if (ms <= 0) return;
    int64_t deadline = now_mono_ms() + ms;
    while (!g_stop_main) {
        if (g_wake_reason) return;
        int64_t left = deadline - now_mono_ms();
        if (left <= 0) return;
        if (left > 1000) left = 1000;
        xfer_reap(now_mono_ms());
        struct pollfd fds[2];
        int nfds = 0, wake_i = -1, stop_i = -1;
        if (g_wake_rd >= 0) {
            wake_i = nfds;
            fds[nfds].fd = g_wake_rd;
            fds[nfds].events = POLLIN;
            fds[nfds].revents = 0;
            nfds++;
        }
        if (g_main_stop_rd >= 0) {
            stop_i = nfds;
            fds[nfds].fd = g_main_stop_rd;
            fds[nfds].events = POLLIN;
            fds[nfds].revents = 0;
            nfds++;
        }
        int pr = poll(fds, nfds, (int)left);
        if (pr > 0) {
            if (wake_i >= 0 && (fds[wake_i].revents & POLLIN)) consume_wake();
            if (stop_i >= 0 && (fds[stop_i].revents & POLLIN)) record_main_stop();
        }
    }
}

void idle_until_stopped(void) {
    fprintf(stderr, "fuse-agent: no Fuse account is paired any more; idle until reinstalled\n");
    while (!g_stop_main) {
        wait_interruptible_ms(60000);
        wake_take();
    }
}

/* The account removed this machine: forget its token (other profiles stay). */
static void drop_revoked_profile(void) {
    fprintf(stderr, "fuse-agent: %s removed this machine (token %.6s...); dropping that account\n", g_url, g_token);
    const char *drop[] = {g_token};
    if (g_config[0] && config_update(g_config, NULL, NULL, drop, 1, -1) != 0)
        fprintf(stderr, "fuse-agent: could not remove it from %s: %s\n", g_config, strerror(errno));
}

int session_loop(void) {
    struct url base, u;
    if (parse_url(g_url, &base) != 0) die("invalid url");
    update_exec_veto = work_waiting;
    u = base;
    if (url_join_path(&u, "/agent/v1/connect") != 0) die("invalid url");
    char host[128], user[64];
    hostname_user(host, sizeof(host), user, sizeof(user));
    int fail_index = 0;
    int auth_backoff = 0;
    int revoked = 0;
    int ever_connected = 0;
    int attempts = 0;
    /* Rock-solid connections never see the top-of-loop check, so poll the
     * manifest periodically while connected (only while idle). First check
     * soon after connecting so restarts pick up releases quickly. */
    int64_t next_update_ms = now_mono_ms() + UPDATE_SOON_MS;
    int64_t next_exec_ms = 0;
    /* Names this process to the server: jobs parked by a session of another
     * process can never be answered, so the server fails them at once. */
    char inst[17];
    unsigned long long r;
    if (getrandom(&r, sizeof(r), GRND_NONBLOCK) != (ssize_t)sizeof(r))
        r = ((unsigned long long)getpid() << 32) ^ (unsigned long long)now_mono_ms();
    snprintf(inst, sizeof(inst), "%016llx", r);
    start_watch_thread();
    while (!g_stop_main) {
        /* A stop that arrived before the first poll (e.g. during startup)
         * is still queued in the stop pipe: honor it before any network work. */
        if (g_main_stop_rd >= 0) {
            struct pollfd sp = {g_main_stop_rd, POLLIN, 0};
            if (poll(&sp, 1, 0) > 0 && (sp.revents & POLLIN)) {
                record_main_stop();
                break;
            }
        }
        attempts++;
        consume_wake();
        int wake = wake_take(); /* consume then take: no lost reset */
        /* No update fetch here: it cost a whole extra TLS connection before
         * every reconnect. update_check_after_connect checks soon instead.
         * Committing an already staged build needs no network. */
        if (update_exec_pending() && agent_idle()) maybe_update(UPDATE_EXEC);
        if (wake == WAKE_RESUME) fprintf(stderr, "fuse-agent: resume detected\n");
        else if (wake == WAKE_NETWORK) fprintf(stderr, "fuse-agent: network up\n");
        if (ever_connected || attempts > 1)
            fprintf(stderr, "fuse-agent: reconnect attempt %d\n", attempts);

        struct tls t;
        if (tls_connect(&t, &u) != 0 || ws_handshake(&t, &u) != 0) {
            tls_close(&t);
            if (fail_index < BACKOFF_MAX_INDEX) fail_index++;
            int wait_ms = reconnect_backoff_ms(fail_index, (unsigned)rand());
            fprintf(stderr, "fuse-agent: connect failed; retry in %dms\n", wait_ms);
            wait_interruptible_ms(wait_ms);
            continue;
        }
        cJSON *hello = cJSON_CreateObject();
        cJSON_AddNumberToObject(hello, "v", 1);
        cJSON_AddStringToObject(hello, "t", "hello");
        if (g_code[0]) cJSON_AddStringToObject(hello, "code", g_code);
        if (g_token[0]) cJSON_AddStringToObject(hello, "token", g_token);
        cJSON_AddStringToObject(hello, "hostname", host);
        cJSON_AddStringToObject(hello, "user", user);
        cJSON_AddStringToObject(hello, "os", "linux");
        cJSON_AddStringToObject(hello, "arch", arch_sku());
        cJSON_AddStringToObject(hello, "ver", FUSE_AGENT_VERSION);
        cJSON_AddStringToObject(hello, "inst", inst);
        cJSON_AddItemToObject(hello, "caps", cJSON_CreateStringArray((const char *[]){"pty"}, 1));
        {
            /* Shells still open, so a restarted server can cancel the ones
             * it no longer knows. */
            char ids[PTY_MAX][PTY_ID_LEN + 1];
            int n = pty_open_ids(ids);
            cJSON *ptys = cJSON_AddArrayToObject(hello, "ptys");
            for (int i = 0; i < n; i++) cJSON_AddItemToArray(ptys, cJSON_CreateString(ids[i]));
        }
        {
            /* Commands it started before a restart go on; one missing here is lost. */
            char ids[JOBS_HELD_MAX][16];
            int n = jobs_held(ids);
            cJSON *jobs = cJSON_AddArrayToObject(hello, "jobs");
            for (int i = 0; i < n; i++) cJSON_AddItemToArray(jobs, cJSON_CreateString(ids[i]));
        }
        char *hs = cJSON_PrintUnformatted(hello);
        cJSON_Delete(hello);
        if (!hs || ws_send_text(&t, hs) != 0) {
            free(hs);
            tls_close(&t);
            if (fail_index < BACKOFF_MAX_INDEX) fail_index++;
            int wait_ms = reconnect_backoff_ms(fail_index, (unsigned)rand());
            fprintf(stderr, "fuse-agent: disconnected (hello failed); reconnecting\n");
            wait_interruptible_ms(wait_ms);
            continue;
        }
        free(hs);
        char *first = ws_read_text(&t, NULL, NULL);
        if (!first) {
            tls_close(&t);
            if (fail_index < BACKOFF_MAX_INDEX) fail_index++;
            int wait_ms = reconnect_backoff_ms(fail_index, (unsigned)rand());
            fprintf(stderr, "fuse-agent: disconnected (no hello reply); reconnecting\n");
            wait_interruptible_ms(wait_ms);
            continue;
        }
        cJSON *reply = cJSON_Parse(first);
        free(first);
        const char *typ = json_cstr(reply, "t", "");
        if (strcmp(typ, "hello_ok") != 0) {
            const char *err = json_cstr(reply, "error", "auth failed");
            char errbuf[256];
            snprintf(errbuf, sizeof(errbuf), "%s", err);
            sanitize_log(errbuf);
            fprintf(stderr, "fuse-agent: %s\n", errbuf);
            /* A server that sends "code" says auth outright; older ones are
             * classified by their wording. */
            const char *code = json_cstr(reply, "code", "");
            int auth = code[0] ? strcmp(code, "auth") == 0
                               : strstr(errbuf, "invalid") || strstr(errbuf, "expired") || strstr(errbuf, "token");
            revoked = revoked_streak(revoked, reply);
            cJSON_Delete(reply);
            tls_close(&t);
            if (revoked >= REVOKED_DROP_AFTER) {
                /* A lone profile idles instead of exiting. Hang up its shells
                 * before even waiting on the config lock. */
                jobs_shutdown();
                drop_revoked_profile();
                return EXIT_REVOKED;
            }
            if (auth) {
                /* Revoked or expired credential. Never hot-exit: systemd would
                   restart-loop. Retry slowly; the host may be re-enabled. */
                auth_backoff = auth_backoff < 60 ? 60 : (auth_backoff * 2 > 600 ? 600 : auth_backoff * 2);
                wait_interruptible_ms(auth_backoff * 1000);
                continue;
            }
            if (fail_index < BACKOFF_MAX_INDEX) fail_index++;
            int wait_ms = reconnect_backoff_ms(fail_index, (unsigned)rand());
            wait_interruptible_ms(wait_ms);
            continue;
        }
        const char *tok = json_cstr(reply, "token", "");
        if (tok[0]) {
            /* Reject rather than truncate: a clipped token persisted to
             * config would auth-fail forever after the next restart. */
            if (strlen(tok) >= sizeof(g_token)) {
                fprintf(stderr, "fuse-agent: server token too long\n");
                cJSON_Delete(reply);
                tls_close(&t);
                wait_interruptible_ms(60000);
                continue;
            }
            strcpy(g_token, tok);
            g_code[0] = 0;
            if (g_config[0] && config_update(g_config, g_url, g_token, NULL, 0, -1) != 0)
                fprintf(stderr, "fuse-agent: could not save the device token to %s: %s; "
                        "this connector will need a new install code after it restarts\n",
                        g_config, strerror(errno));
        }
        {
            char alias[128];
            snprintf(alias, sizeof(alias), "%s", json_cstr(reply, "alias", "machine"));
            sanitize_log(alias);
            fprintf(stderr, "fuse-agent: connected as %s\n", alias);
        }
        cJSON_Delete(reply);
        pty_reconnected();
        auth_backoff = 0;
        revoked = 0;
        attempts = 0;
        ever_connected = 1;
        next_update_ms = update_check_after_connect(next_update_ms, now_mono_ms());
        int replaced = 0;
        const char *drop_reason = NULL;
        int got_frame = 0;
        int64_t session_start = now_mono_ms();
        struct conn_watch watch;
        conn_watch_init(&watch, session_start, now_boot_ms());
        set_live_fd(t.fd);
        s_live_tls = &t;
        while (!g_stop_main) {
            int send_ping = 0;
            consume_wake();
            int wake_now = wake_take();
            drop_reason = conn_watch_tick(&watch, now_mono_ms(), now_boot_ms(), wake_now, &send_ping);
            if (drop_reason) break;
            if (send_ping) {
                static const char ping_json[] = "{\"v\":1,\"t\":\"ping\"}";
                if (ws_send(&t, 1, (const unsigned char *)ping_json, sizeof(ping_json) - 1) != 0) {
                    int werr = g_wake_reason;
                    drop_reason = (werr && wake_reason_str(werr)[0]) ? wake_reason_str(werr)
                                                                     : "io error";
                    break;
                }
                conn_watch_sent_ping(&watch, now_mono_ms());
            }
            stats_tick(now_mono_ms());
            xfer_reap(now_mono_ms()); /* the loop wakes at least once a second */
            /* Terminal output after the job frames: a flood never delays a
             * result, chunk or pong. */
            if (out_flush(&t) != 0 || pty_flush(&t) != 0) {
                drop_reason = "io error";
                break;
            }
            /* Fetch and stage on a background thread, so jobs never wait on
             * a download; this thread only execs into a staged build, idle. */
            if (g_auto_update && now_mono_ms() >= next_update_ms) {
                update_start_background();
                next_update_ms = now_mono_ms() + UPDATE_EVERY_MS;
            }
            if (update_exec_pending() && now_mono_ms() >= next_exec_ms) {
                next_exec_ms = now_mono_ms() + 5000;
                if (agent_idle()) maybe_update(UPDATE_EXEC); /* execv; returns if work waits */
            }
            if (SSL_pending(t.ssl) == 0 && t.pb_off >= t.pb_len) {
                /* Frames left by the bounded flush: only peek at the socket,
                 * so inbound jobs and cancels interleave with heavy output. */
                pthread_mutex_lock(&g_out_mu);
                int pending_out = g_out_n;
                pthread_mutex_unlock(&g_out_mu);
                if (!pending_out) pending_out = pty_pending();
                struct pollfd p[3];
                int n = 1;
                int wake_i = -1, stop_i = -1;
                p[0].fd = t.fd;
                p[0].events = POLLIN;
                p[0].revents = 0;
                if (g_wake_rd >= 0) {
                    wake_i = n;
                    p[n].fd = g_wake_rd;
                    p[n].events = POLLIN;
                    p[n].revents = 0;
                    n++;
                }
                if (g_main_stop_rd >= 0) {
                    stop_i = n;
                    p[n].fd = g_main_stop_rd;
                    p[n].events = POLLIN;
                    p[n].revents = 0;
                    n++;
                }
                int64_t now = now_mono_ms();
                int pr = poll(p, n, pending_out ? 0 : stats_wait_ms(now, conn_watch_wait_ms(&watch, now)));
                if (wake_i >= 0 && (p[wake_i].revents & POLLIN)) consume_wake();
                if (stop_i >= 0 && (p[stop_i].revents & POLLIN)) record_main_stop();
                if (pr < 0) {
                    if (errno == EINTR) continue;
                    drop_reason = "io error";
                    break;
                }
                if (g_stop_main) break; /* loop condition exits, then cleanup */
                if (g_wake_reason) continue;
                if (p[0].revents & (POLLERR | POLLHUP | POLLNVAL)) {
                    drop_reason = "socket closed";
                    break;
                }
                if (pr == 0 || !(p[0].revents & POLLIN)) continue;
            }
            int opcode = 0;
            size_t n_in = 0;
            char *msg = ws_read_text(&t, &opcode, &n_in);
            if (!msg) {
                int wdrop = g_wake_reason;
                drop_reason = wdrop ? wake_reason_str(wdrop) : "socket closed";
                if (!drop_reason[0]) drop_reason = "socket closed";
                break;
            }
            conn_watch_got_rx(&watch, now_mono_ms());
            got_frame = 1;
            if (opcode == 9) {
                int prc = ws_send(&t, 10, (const unsigned char *)msg, n_in);
                free(msg);
                if (prc != 0) {
                    drop_reason = "io error";
                    break;
                }
                continue;
            }
            if (opcode == 10) {
                free(msg);
                continue;
            }
            if (opcode == 2) {
                pty_input((const unsigned char *)msg, n_in);
                free(msg);
                continue;
            }
            cJSON *o = cJSON_Parse(msg);
            free(msg);
            if (!o) continue;
            const char *tt = json_cstr(o, "t", "");
            if (strcmp(tt, "job") == 0) {
                char jid[16] = {0};
                json_str(o, "id", jid, sizeof(jid));
                /* job_reserve rejects oversized ids; a truncated jid here
                 * would reserve under a different key than the wire id. */
                if (jid[0] && strlen(json_cstr(o, "id", "")) < sizeof(jid) && !job_admit(jid)) {
                    /* Duplicate live id (or no free slot): never share a
                     * slot with the job already running under it. */
                    send_res(&t, jid, 0, 1, "", "", "agent is busy");
                    cJSON_Delete(o);
                    continue;
                }
                enqueue_job(&t, o); /* ownership moves to the worker */
                o = NULL;
            } else if (strcmp(tt, "cancel") == 0) {
                jobs_cancel(json_cstr(o, "id", ""));
            } else if (strcmp(tt, "pty_resize") == 0) {
                pty_resize(json_cstr(o, "id", ""), json_int(o, "cols", 0), json_int(o, "rows", 0));
            } else if (strcmp(tt, "pty_ack") == 0) {
                cJSON *n = cJSON_GetObjectItemCaseSensitive(o, "n");
                if (cJSON_IsNumber(n)) pty_ack(json_cstr(o, "id", ""), n->valuedouble);
             } else if (strcmp(tt, "bye") == 0) {
                if (strcmp(json_cstr(o, "reason", ""), "replaced") == 0) replaced = 1;
                drop_reason = replaced ? "replaced" : "server bye";
                cJSON_Delete(o);
                break;
            } else if (strcmp(tt, "ping") == 0) {
                static const char pong_json[] = "{\"v\":1,\"t\":\"pong\"}";
                if (ws_send(&t, 1, (const unsigned char *)pong_json, sizeof(pong_json) - 1) != 0) {
                    drop_reason = "io error";
                    cJSON_Delete(o);
                    break;
                }
            } else if (strcmp(tt, "pong") == 0) {
                /* liveness already recorded via conn_watch_got_rx */
            } else if (strcmp(tt, "stats") == 0) {
                stats_set(json_bool(o, "on"), json_int(o, "ms", 2000), now_mono_ms());
            }
            cJSON_Delete(o);
        }
        set_live_fd(-1);
        s_live_tls = NULL;
        stats_reset(); /* the server asks again on the next session if someone still watches */
        tls_close(&t);
        /* The server forgets its transfers with the session: drop their part files. */
        if (!g_stop_main) {
            xfer_abort_all();
            if (replaced) {
                /* Another instance paired with the same token took over.
                   Retry slowly so two duplicates cannot kick each other. */
                int wait = 120 + rand() % 61;
                fprintf(stderr, "fuse-agent: replaced by another instance; retrying in %ds\n", wait);
                wait_interruptible_ms(wait * 1000);
                attempts = 0;
            } else {
                int wake_now = wake_take(); /* consume then take */
                if (wake_now == WAKE_RESUME || (drop_reason && strcmp(drop_reason, "resume") == 0))
                    fprintf(stderr, "fuse-agent: resume detected\n");
                else if (wake_now == WAKE_NETWORK ||
                         (drop_reason && strcmp(drop_reason, "network change") == 0))
                    fprintf(stderr, "fuse-agent: network up\n");
                fail_index = fail_index_after_session(fail_index, now_mono_ms() - session_start, got_frame);
                int wait_ms = reconnect_backoff_ms(fail_index, (unsigned)rand());
                fprintf(stderr, "fuse-agent: disconnected (%s); reconnecting in %dms\n",
                        drop_reason ? drop_reason : "socket closed", wait_ms);
                wait_interruptible_ms(wait_ms);
                if (!fail_index) attempts = 0;
            }
        }
    }
    /* KillMode=process leaves the unit's processes alone on stop: end the
     * jobs still running, as a cancel would (their process groups). What a
     * job detached into its own session (setsid) keeps running. */
    jobs_shutdown();
    return 0;
}

/* One-shot pair: connect, hello, merge the token into the config, return. */
int pair_once(void) {
    struct url base, u;
    if (parse_url(g_url, &base) != 0) die("invalid url");
    u = base;
    if (url_join_path(&u, "/agent/v1/connect") != 0) die("invalid url");
    struct profiles ps;
    if (config_read(g_config, &ps) != 0 && errno != ENOENT) die("could not read %s: %s", g_config, strerror(errno));
    struct tls t;
    if (tls_connect(&t, &u) != 0) die("tls connect failed (need outbound HTTPS to %s)", g_url);
    if (ws_handshake(&t, &u) != 0) die("websocket handshake failed");
    char host[128], user[64];
    hostname_user(host, sizeof(host), user, sizeof(user));
    cJSON *hello = cJSON_CreateObject();
    cJSON_AddNumberToObject(hello, "v", 1);
    cJSON_AddStringToObject(hello, "t", "hello");
    /* The tokens this config already holds for this server: an account that
     * already has this machine gets its own token back, not a second one. */
    const char *have[PAIR_HAVE_MAX];
    int nhave = 0;
    if (g_code[0]) {
        cJSON_AddStringToObject(hello, "code", g_code);
        for (int i = 0; i < ps.n && nhave < PAIR_HAVE_MAX; i++)
            if (url_same(ps.p[i].url, g_url)) have[nhave++] = ps.p[i].token;
        if (nhave) cJSON_AddItemToObject(hello, "have", cJSON_CreateStringArray(have, nhave));
    } else if (g_token[0]) cJSON_AddStringToObject(hello, "token", g_token);
    cJSON_AddStringToObject(hello, "hostname", host);
    cJSON_AddStringToObject(hello, "user", user);
    cJSON_AddStringToObject(hello, "os", "linux");
    cJSON_AddStringToObject(hello, "arch", arch_sku());
    cJSON_AddStringToObject(hello, "ver", FUSE_AGENT_VERSION);
    char *hs = cJSON_PrintUnformatted(hello);
    cJSON_Delete(hello);
    if (!hs || ws_send_text(&t, hs) != 0) die("hello failed");
    free(hs);
    char *first = ws_read_text(&t, NULL, NULL);
    if (!first) die("no hello reply");
    cJSON *reply = cJSON_Parse(first);
    free(first);
    if (strcmp(json_cstr(reply, "t", ""), "hello_ok") != 0) {
        char errbuf[256];
        snprintf(errbuf, sizeof(errbuf), "%s", json_cstr(reply, "error", "pairing failed"));
        sanitize_log(errbuf);
        die("%s", errbuf);
    }
    const char *tok = json_cstr(reply, "token", "");
    if (tok[0]) {
        if (strlen(tok) >= sizeof(g_token)) die("server token too long");
        strcpy(g_token, tok);
    }
    g_code[0] = 0;
    /* Accounts that removed this machine: only tokens sent in have count. */
    const char *dead[PAIR_HAVE_MAX];
    int ndead = 0;
    cJSON *d;
    cJSON_ArrayForEach(d, cJSON_GetObjectItemCaseSensitive(reply, "dead")) {
        if (!cJSON_IsString(d) || !d->valuestring) continue;
        for (int i = 0; i < nhave && ndead < PAIR_HAVE_MAX; i++)
            if (strcmp(have[i], d->valuestring) == 0) dead[ndead++] = have[i];
    }
    for (int i = 0; i < ndead; i++) fprintf(stderr, "fuse-agent: dropping removed account (token %.6s...)\n", dead[i]);
    if (config_update(g_config, g_url, g_token, dead, ndead, 1) != 0) die("could not write %s", g_config);
    {
        char alias[128];
        snprintf(alias, sizeof(alias), "%s", json_cstr(reply, "alias", "machine"));
        sanitize_log(alias);
        fprintf(stderr, "fuse-agent: paired as %s\n", alias);
    }
    cJSON_Delete(reply);
    tls_close(&t);
    return 0;
}
