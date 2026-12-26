#ifndef FUSE_FILES_H
#define FUSE_FILES_H

/* Read-side filesystem ops: path expansion, text/binary reads, listings. */

#include <stddef.h>
#include <stdint.h>

#include "agent.h"

/* 2 GiB: copy_file reads whole files; image reads keep the server's own
 * 20 MiB limit. Keep in sync with binaryFileMax in agent/windows/fs.go. */
#define BINARY_FILE_MAX (2048LL * 1024 * 1024)
/* 180 KiB: base64 plus the result envelope stays under the hub's
 * RESULT_CHARS (262144) clip. Keep in sync with binaryChunkMax in
 * agent/windows/fs.go and _BINARY_CHUNK in app/workspace.py. */
#define BINARY_CHUNK_MAX 184320

int expand_home(const char *path, char *out, size_t cap);
char *read_binary(const char *path, int64_t offset, int limit);
int read_file_slice(const char *path, int offset, int limit, char *out, size_t cap);
#define TEXT_SCAN_MAX (64 * 1024 * 1024)
#define TEXT_PAGE_MAX (60 * 1024)
char *read_file_page(const char *path, int offset, int limit, int64_t cursor, const char *expected);
/* First complete lines of UTF-8 text. A byte-limited edit sample is omitted. */
int text_prefix(const char *text, size_t len, int limit, int sample);
char *browse_json(const char *path);
/* -1 on error, 0 if complete, 1 if clipped. */
int list_dir(const char *path, char *out, size_t cap);

#endif
