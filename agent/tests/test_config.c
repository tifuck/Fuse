/* agent.conf profiles: legacy file, extra= lines, dedupe, locked updates,
 * the empty state, and the revoked-reply counter. Files live in a temp dir. */
#include "../src/agent.h"
#include "../src/config.h"
#include "../src/jobs.h"
#include "../src/session.h"
#include <assert.h>
#include <sys/stat.h>

static char dir[] = "/tmp/fuse-test-config.XXXXXX";
static char conf[PATH_MAX];

static void put(const char *text) {
    FILE *f = fopen(conf, "w");
    assert(f && fputs(text, f) >= 0 && fclose(f) == 0);
}

static void expect_file(const char *want) {
    char got[2048] = {0};
    FILE *f = fopen(conf, "r");
    assert(f);
    size_t n = fread(got, 1, sizeof(got) - 1, f);
    fclose(f);
    got[n] = 0;
    if (strcmp(got, want) != 0) {
        fprintf(stderr, "got:\n%s\nwant:\n%s\n", got, want);
        assert(0);
    }
}

static void fresh_user_dirs(void) {
    assert(prepare_user_dirs(dir) == 0 && prepare_user_dirs(dir) == 0);
    char path[PATH_MAX];
    snprintf(path, sizeof(path), "%s/.config/systemd/user", dir);
    assert(rmdir(path) == 0);
    FILE *f = fopen(path, "w");
    assert(f && fclose(f) == 0);
    assert(prepare_user_dirs(dir) == -1 && errno == ENOTDIR);
    assert(unlink(path) == 0);
    const char *dirs[] = {".config/systemd", ".config/fuse-agent", ".config", ".local/bin", ".local"};
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); i++) {
        snprintf(path, sizeof(path), "%s/%s", dir, dirs[i]);
        assert(rmdir(path) == 0);
    }
}

static void failed_config_reads(void) {
    struct profiles ps;
    /* A directory opens, then fails on read. A loop fails at open. Neither
     * can be treated as the empty config of a fresh installation. */
    assert(mkdir(conf, 0700) == 0);
    assert(config_read(conf, &ps) == -1 && errno == EISDIR && !ps.n);
    assert(config_update(conf, NULL, NULL, NULL, 0, 1) == -1 && errno == EISDIR);
    assert(rmdir(conf) == 0 && symlink("agent.conf", conf) == 0);
    assert(config_update(conf, NULL, NULL, NULL, 0, 1) == -1 && errno == ELOOP);
    struct stat st;
    assert(lstat(conf, &st) == 0 && S_ISLNK(st.st_mode) && unlink(conf) == 0);
    assert(config_update(conf, "https://a.test", "fa_one", NULL, 0, 1) == 0);
    expect_file("url=https://a.test\ntoken=fa_one\nauto_update=1\n");

    /* A good prefix does not make a clipped credential safe to rewrite. */
    char text[1536];
    const char *keys[] = {"url=", "token=", "extra=https://b.test ", "#"};
    for (size_t i = 0; i < sizeof(keys) / sizeof(keys[0]); i++) {
        snprintf(text, sizeof(text), "url=https://a.test\ntoken=fa_one\n%s%0*d\n", keys[i], i == 3 ? 1100 : 300, 0);
        put(text);
        assert(config_read(conf, &ps) == -1 && errno == EOVERFLOW && !ps.n && !ps.url[0]);
        assert(config_update(conf, NULL, NULL, NULL, 0, 0) == -1 && errno == EOVERFLOW);
        expect_file(text);
    }
    assert(unlink(conf) == 0);
}

static cJSON *reply(const char *json) {
    cJSON *o = cJSON_Parse(json);
    assert(o);
    return o;
}

int main(void) {
#if defined(__aarch64__)
    assert(!strcmp(arch_sku(), "linux-arm64"));
#elif defined(__x86_64__) && !defined(__ILP32__)
    assert(!strcmp(arch_sku(), "linux-amd64"));
#else
    assert(!arch_sku()[0]);
#endif
    assert(mkdtemp(dir));
    snprintf(conf, sizeof(conf), "%s/agent.conf", dir);
    fresh_user_dirs();
    failed_config_reads();
    struct profiles ps;

    /* Missing file, then an existing single-account install. */
    assert(config_read(conf, &ps) == -1 && ps.n == 0);
    put("url=https://a.test\ntoken=fa_one\nauto_update=1\n");
    assert(config_read(conf, &ps) == 0 && ps.n == 1 && ps.auto_update == 1);
    assert(!strcmp(ps.p[0].url, "https://a.test") && !strcmp(ps.p[0].token, "fa_one"));
    assert(load_config(conf, 0) == 0 && !strcmp(g_url, "https://a.test") && !strcmp(g_token, "fa_one"));
    /* Rewriting it keeps exactly the legacy layout older binaries read. */
    assert(config_update(conf, NULL, NULL, NULL, 0, -1) == 0);
    expect_file("url=https://a.test\ntoken=fa_one\nauto_update=1\n");

    /* Extras in file order; malformed lines and a duplicate token skipped. */
    put("url=https://a.test\ntoken=fa_one\nauto_update=0\nunknown=1\n"
        "extra=https://a.test fa_two\nextra=\nextra=nospace\nextra=a b c\nextra= fa_x\nextra=https://b.test \n"
        "extra=https://b.test fa_one\nextra=https://b.test/ fa_three\n");
    assert(config_read(conf, &ps) == 0 && ps.n == 3);
    assert(!strcmp(ps.p[1].token, "fa_two") && !strcmp(ps.p[2].url, "https://b.test/"));
    assert(config_update(conf, NULL, NULL, NULL, 0, 1) == 0);
    expect_file("url=https://a.test\ntoken=fa_one\nauto_update=1\n"
                "extra=https://a.test fa_two\nextra=https://b.test/ fa_three\n");

    /* Explicit credentials win, and a URL alone can only use that server's profile. */
    strcpy(g_url, "https://b.test");
    strcpy(g_token, "fa_cli");
    assert(load_config(conf, 1) == 0 && !strcmp(g_url, "https://b.test") && !strcmp(g_token, "fa_cli"));
    g_token[0] = 0;
    strcpy(g_code, "fuse_code");
    assert(load_config(conf, 1) == 0 && !g_token[0] && !strcmp(g_url, "https://b.test"));
    g_code[0] = 0;
    assert(load_config(conf, 1) == 0 && !strcmp(g_token, "fa_three"));
    strcpy(g_url, "https://other.test");
    g_token[0] = 0;
    assert(load_config(conf, 1) == 0 && !g_token[0]);

    /* Add: a held token adds nothing, a new one is appended; drops apply first. */
    assert(config_update(conf, "https://b.test", "fa_two", NULL, 0, -1) == 0);
    assert(config_read(conf, &ps) == 0 && ps.n == 3);
    const char *drop1[] = {"fa_one", "fa_unknown"};
    assert(config_update(conf, "https://c.test", "fa_four", drop1, 2, -1) == 0);
    expect_file("url=https://a.test\ntoken=fa_two\nauto_update=1\n"
                "extra=https://b.test/ fa_three\nextra=https://c.test fa_four\n");

    /* No profile left: url= keeps the last url, token= is empty. */
    const char *drop_all[] = {"fa_two", "fa_three", "fa_four"};
    assert(config_update(conf, NULL, NULL, drop_all, 3, -1) == 0);
    expect_file("url=https://c.test\ntoken=\nauto_update=1\n");
    assert(config_read(conf, &ps) == 0 && ps.n == 0 && !strcmp(ps.url, "https://c.test"));
    g_token[0] = 0;
    assert(load_config(conf, 0) == 0 && !strcmp(g_url, "https://c.test") && !g_token[0]);

    /* Empty token= with extras: the first extra becomes profile 0. */
    put("url=https://a.test\ntoken=\nextra=https://b.test fa_b\n");
    assert(config_read(conf, &ps) == 0 && ps.n == 1 && !strcmp(ps.url, "https://b.test"));
    put("");
    assert(config_read(conf, &ps) == 0 && ps.n == 0 && !ps.url[0]);

    /* Values that would break the line format are refused, file untouched. */
    assert(config_update(conf, "https://a.test", "fa_bad token", NULL, 0, -1) != 0);
    assert(config_update(conf, "https://a.test", "fa_bad\ntoken=x", NULL, 0, -1) != 0);
    expect_file("");

    /* A worker picks its profile by id; ids are stable and not the token. */
    put("url=https://a.test\ntoken=fa_one\nextra=https://b.test fa_two\n");
    char id1[17], id2[17];
    profile_id("fa_one", id1);
    profile_id("fa_two", id2);
    assert(strlen(id1) == 16 && strcmp(id1, id2) != 0 && !strstr(id1, "fa_"));
    assert(config_pick(conf, id2) == 0 && !strcmp(g_url, "https://b.test") && !strcmp(g_token, "fa_two"));
    assert(config_pick(conf, "0000000000000000") != 0);

    assert(url_same("https://a.test/", "https://a.test") && !url_same("https://a.test", "https://a.tes"));

    /* Three revoked replies in a row drop a profile; anything else resets. */
    cJSON *rev = reply("{\"t\":\"hello_err\",\"code\":\"auth\",\"revoked\":true}");
    cJSON *dis = reply("{\"t\":\"hello_err\",\"code\":\"auth\"}");
    cJSON *ok = reply("{\"t\":\"hello_ok\"}");
    cJSON *other = reply("{\"t\":\"hello_err\",\"code\":\"busy\",\"revoked\":true}");
    int s = revoked_streak(revoked_streak(0, rev), rev);
    assert(s == 2 && revoked_streak(s, dis) == 0 && revoked_streak(s, ok) == 0 && revoked_streak(s, other) == 0);
    assert(revoked_streak(s, rev) == REVOKED_DROP_AFTER);
    cJSON_Delete(rev);
    cJSON_Delete(dis);
    cJSON_Delete(ok);
    cJSON_Delete(other);

    /* A PTY worker owns the pid itself. Revocation must reach it through
     * the cancel flag even though its registry slot has no pid to kill. */
    struct job *terminal = job_reserve("abcde1234567");
    struct job *queued = job_reserve("waiting");
    assert(terminal && queued && !terminal->pid);
    jobs_cancel("waiting");
    assert(job_cancelled(queued) && !job_cancelled(terminal));
    jobs_cancel(NULL);
    assert(job_cancelled(terminal));

    char lock[PATH_MAX + 8];
    snprintf(lock, sizeof(lock), "%s.lock", conf);
    assert(unlink(conf) == 0 && unlink(lock) == 0 && rmdir(dir) == 0);
    puts("test_config: OK");
    return 0;
}
