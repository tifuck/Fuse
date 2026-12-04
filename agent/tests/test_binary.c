/* Links the connector modules (minus main); does not start a connector. */
#include "../src/agent.h"
#include "../src/config.h"
#include "../src/files.h"
#include "../src/jobs.h"
#include "../src/outq.h"
#include <assert.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#include <openssl/evp.h>
#include <pwd.h>

int main(void) {
    char dir[] = "/tmp/fuse/binary-XXXXXX";
    assert(mkdtemp(dir));
    char path[PATH_MAX], fifo[PATH_MAX];
    snprintf(path, sizeof(path), "%s/image", dir);
    snprintf(fifo, sizeof(fifo), "%s/fifo", dir);
    int fd = open(path, O_CREAT | O_WRONLY, 0600);
    assert(fd >= 0);
    unsigned char bytes[32769];
    for (int i = 0; i < 32769; i++) bytes[i] = (unsigned char)i;
    assert(write(fd, bytes, sizeof(bytes)) == sizeof(bytes));
    close(fd);
    char *js = read_binary(path, 0, 32768);
    assert(js);
    cJSON *r = cJSON_Parse(js); free(js);
    assert(json_int(r, "size", 0) == 32769 && !json_bool(r, "eof"));
    const char *data = json_cstr(r, "data", "");
    unsigned char decoded[32770];
    assert(EVP_DecodeBlock(decoded, (const unsigned char *)data, strlen(data)) == 32769);
    assert(memcmp(decoded, bytes, 32768) == 0);
    char identity[80]; json_str(r, "identity", identity, sizeof(identity));
    cJSON_Delete(r);
    js = read_binary(path, 32768, 32768); assert(js);
    r = cJSON_Parse(js); free(js);
    assert(json_bool(r, "eof") && !strcmp(json_cstr(r, "data", ""), "AA=="));
    assert(!strcmp(identity, json_cstr(r, "identity", ""))); cJSON_Delete(r);
    assert(!read_binary(path, -1, 1));
    assert(!read_binary(path, 0, BINARY_CHUNK_MAX + 1));
    js = read_binary(path, 0, BINARY_CHUNK_MAX); assert(js);
    r = cJSON_Parse(js); free(js);
    assert(json_bool(r, "eof") && !strcmp(identity, json_cstr(r, "identity", ""))); cJSON_Delete(r);
    assert(!read_binary(path, 0, 0));
    assert(!read_binary(dir, 0, 1) && errno == EISDIR);
    assert(mkfifo(fifo, 0600) == 0);
    assert(!read_binary(fifo, 0, 1));
    /* A size change: the identity is stat-based (1.8.0), and a same-size
     * rewrite inside one coarse timestamp tick (ZFS, no multigrain ctime)
     * keeps the same mtime/ctime, so it failed here 13 runs in 20. */
    fd = open(path, O_WRONLY | O_APPEND); assert(fd >= 0);
    assert(write(fd, "z", 1) == 1); close(fd);
    js = read_binary(path, 0, 1); assert(js);
    r = cJSON_Parse(js); free(js);
    assert(strcmp(identity, json_cstr(r, "identity", ""))); cJSON_Delete(r);
    assert(truncate(path, BINARY_FILE_MAX + 1) == 0);
    assert(!read_binary(path, 0, 1) && errno == EFBIG);
    /* 2 GiB exactly (sparse): offsets past 2^31 - 1 pass validation and
     * read without overflow (valueint saturated at INT_MAX). */
    assert(truncate(path, BINARY_FILE_MAX) == 0);
    js = read_binary(path, 2147483000LL, 1000); assert(js);
    r = cJSON_Parse(js); free(js);
    assert(json_bool(r, "eof") && cJSON_GetObjectItem(r, "size")->valuedouble == 2147483648.0);
    assert(strlen(json_cstr(r, "data", "")) == 4 * ((648 + 2) / 3));
    assert(strstr(json_cstr(r, "identity", ""), ":2147483648:")); cJSON_Delete(r);
    {
        static const char *cases[] = {"2147483648", "2147483000", "2147483649", "4294967296.5"};
        for (int i = 0; i < 4; i++) {
            char buf[PATH_MAX + 128];
            snprintf(buf, sizeof(buf), "{\"id\":\"big\",\"op\":\"read_binary\",\"path\":\"%s\",\"offset\":%s}", path, cases[i]);
            cJSON *big = cJSON_Parse(buf);
            handle_job(NULL, big);
            cJSON_Delete(big);
            int at = (g_out_tail + OUT_QMAX - 1) % OUT_QMAX;
            r = cJSON_ParseWithLength((char *)g_outq[at].data, g_outq[at].n);
            assert(r && json_bool(r, "ok") == (i < 2));
            if (i == 0) {
                cJSON *o = cJSON_Parse(json_cstr(r, "out", ""));
                assert(o && json_bool(o, "eof") && !strcmp(json_cstr(o, "data", "bad"), ""));
                cJSON_Delete(o);
            }
            cJSON_Delete(r);
        }
    }
    assert(truncate(path, 0) == 0);
    js = read_binary(path, 0, 1); assert(js);
    r = cJSON_Parse(js); free(js);
    assert(json_bool(r, "eof") && !strcmp(json_cstr(r, "data", "bad"), ""));
    cJSON_Delete(r);
    cJSON *msg = cJSON_Parse("{\"id\":\"bin\",\"op\":\"read_binary\"}");
    cJSON_AddStringToObject(msg, "path", path);
    handle_job(NULL, msg);
    int last = (g_out_tail + OUT_QMAX - 1) % OUT_QMAX;
    r = cJSON_ParseWithLength((char *)g_outq[last].data, g_outq[last].n);
    assert(r && json_bool(r, "ok")); cJSON_Delete(r);
    cJSON_AddNumberToObject(msg, "offset", 0.5);
    handle_job(NULL, msg);
    last = (g_out_tail + OUT_QMAX - 1) % OUT_QMAX;
    r = cJSON_ParseWithLength((char *)g_outq[last].data, g_outq[last].n);
    assert(r && !json_bool(r, "ok")); cJSON_Delete(r); cJSON_Delete(msg);
    /* A plain exec returns a 200-match grep whole (it was cut at 8 KB), and
     * commands get HOME even when the unit started the connector without it. */
    unsetenv("HOME");
    ensure_home_env();
    msg = cJSON_Parse("{\"id\":\"big\",\"op\":\"exec\",\"cwd\":\"/tmp\"}");
    cJSON_AddStringToObject(msg, "cmd", "head -c 20000 /dev/zero | tr '\\0' a; printf %s \"$HOME\" >&2");
    handle_job(NULL, msg);
    cJSON_Delete(msg);
    last = (g_out_tail + OUT_QMAX - 1) % OUT_QMAX;
    r = cJSON_ParseWithLength((char *)g_outq[last].data, g_outq[last].n);
    assert(r && json_bool(r, "ok") && !json_bool(r, "truncated"));
    assert(strlen(json_cstr(r, "out", "")) == 20000);
    assert(strcmp(json_cstr(r, "err", ""), getpwuid(getuid())->pw_dir) == 0);
    cJSON_Delete(r);
    unlink(fifo); unlink(path); rmdir(dir);
    return 0;
}
