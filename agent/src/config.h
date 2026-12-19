#ifndef FUSE_CONFIG_H
#define FUSE_CONFIG_H

/* Pairing credentials and the agent.conf file they persist to. */

#include <limits.h>
#include <stddef.h>

extern char g_url[256];
extern char g_token[192];
extern char g_code[128];
extern char g_config[PATH_MAX];
extern int g_auto_update;

/* A profile is one Fuse account this connector serves. */
#define MAX_PROFILES 32
struct profile {
    char url[256];
    char token[192];
};
struct profiles {
    char url[256]; /* url=: profile 0's, or the last one's once none is left */
    int auto_update;
    int n;
    struct profile p[MAX_PROFILES];
};

int config_read(const char *path, struct profiles *ps);
int config_write(const char *path, const struct profiles *ps);
/* Locked read-modify-write of the file at path: drops the profiles whose
 * token is in drop, appends (url, add) unless that token is held already,
 * sets auto_update unless it is -1. 0 or -1 (errno set). */
int config_update(const char *path, const char *url, const char *add, const char *const *drop, int ndrop,
                  int auto_update);
/* Loads the profile whose profile_id is id into g_url/g_token. */
int config_pick(const char *path, const char *id);
/* Non-secret name of a profile: first 16 hex chars of sha256(token). */
void profile_id(const char *token, char id[17]);
/* Same server: urls equal after trimming one trailing "/". */
int url_same(const char *a, const char *b);
/* cli: explicit connection arguments take precedence over stored defaults. */
int load_config(const char *path, int cli);
int prepare_user_dirs(const char *home);
void default_config_path(char *dst, size_t cap, int system_wide);
void ensure_home_env(void);
void hostname_user(char *host, size_t hcap, char *user, size_t ucap);
const char *arch_sku(void);

#endif
