#ifndef FUSE_SESSION_H
#define FUSE_SESSION_H

/* Connect/hello/session loop; pair_once is the install-time one-shot. */

#include "cJSON.h"

/* session_loop's return (and a profile worker's exit status) once its
 * account removed this machine: the profile is gone from the config. */
#define EXIT_REVOKED 78
#define REVOKED_DROP_AFTER 3
#define PAIR_HAVE_MAX 16

int session_loop(void);
/* Pairs with g_code and merges the token into g_config (auto_update=1). */
int pair_once(void);
int revoked_streak(int streak, cJSON *reply);
void idle_until_stopped(void);

#endif
