#ifndef FUSE_EDIT_H
#define FUSE_EDIT_H

/* Write-side filesystem ops: atomic/whole-file writes and exact edits. */

#include <stddef.h>
#include <sys/stat.h>
#include <sys/types.h>

#include "agent.h"

/* 0 on success, -1 on failure with the file unchanged, -2 when an in-place
 * rewrite failed and the file may now be partially written. errno is set. */
int write_file_atomic(const char *path, const char *content);
/* On success old_size is the previous byte count, or -1 for a new target. */
int write_file_atomic_info(const char *path, const char *content, long max, const struct stat *expected, off_t *old_size);
/* expected is the version read by replace, or NULL for a whole-file write. */
int write_file_atomic_limit(const char *path, const char *content, long max, const struct stat *expected);
int file_version_matches_at(int dfd, const char *name, const struct stat *expected);
mode_t current_umask(void);
int load_whole(const char *path, char **buf, size_t *len, struct stat *version, const char *expected_sha256);
char *crlf_expand(const char *s, size_t n);
int apply_edit(char **bufp, size_t *lenp, const char *old, const char *newv, int all,
               long *reps_out, char *why, size_t whylen);

#endif
