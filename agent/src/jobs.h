#ifndef FUSE_JOBS_H
#define FUSE_JOBS_H

/* Job registry (cancel + pid), worker pool, intake queue, op dispatch. */

#include <pthread.h>
#include <signal.h>
#include <sys/types.h>

#include "agent.h"

struct job {
    char id[16];
    pid_t pid;
    volatile sig_atomic_t cancel;
    uint64_t xfer_gen; /* session at admission, before waiting in the queue */
};

extern struct job g_jobs[];
extern pthread_mutex_t g_job_mu;
extern int g_busy;
extern int g_qcount;

struct tls;

struct job *job_reserve(const char *id);
int job_admit(const char *id);
int job_cancelled(struct job *j);
/* NULL cancels the entire profile's jobs, including queued and PTY jobs. */
void jobs_cancel(const char *id);
void jobs_shutdown(void);
void enqueue_job(struct tls *t, cJSON *owned);
void handle_job(struct tls *t, cJSON *msg);
pthread_mutex_t *mutation_lock(const char *path);
int agent_idle(void);
#define JOBS_HELD_MAX (MAX_JOBS + OUT_QMAX)
/* The ids of the jobs still held here, each once; returns how many. */
int jobs_held(char ids[JOBS_HELD_MAX][16]);

#endif
