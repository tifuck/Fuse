VERSION := $(shell cat VERSION)
CC ?= gcc
CFLAGS ?= -O2 -Wall -Wextra -std=c11 -D_GNU_SOURCE
CPPFLAGS += -D_FILE_OFFSET_BITS=64 -Ithird_party -Isrc -DFUSE_AGENT_VERSION=\"$(VERSION)\" -include src/glibc_floor.h
# Oldest glibc the Linux binaries may need: RHEL 9, Ubuntu 22.04, Debian 12.
GLIBC_FLOOR := 2.34
OBJDUMP ?= objdump
# Check objdump separately: a pipeline would hide a failed inspection behind tail.
glibc_check = symbols=$$($(OBJDUMP) -T $(1)) || { echo "cannot inspect $(1)" >&2; rm -f $(1); exit 1; }; \
  max=$$(printf '%s\n' "$$symbols" | grep -oE 'GLIBC_[0-9]+(\.[0-9]+)+' | sed 's/GLIBC_//' | sort -uV | tail -1); \
  if [ -z "$$max" ]; then echo "no glibc versions in $(1)" >&2; rm -f $(1); exit 1; fi; \
  if [ "$$(printf '%s\n%s\n' "$$max" $(GLIBC_FLOOR) | sort -V | tail -1)" != $(GLIBC_FLOOR) ]; then \
    echo "$(1) needs glibc $$max, floor is $(GLIBC_FLOOR)" >&2; rm -f $(1); exit 1; fi
# Explicit, not the distro gcc's defaults: a binary that runs as root must
# not lose these on another toolchain.
HARDEN := -fstack-protector-strong -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=3 -fPIE -pie \
          -Wl,-z,relro,-z,now -Wl,-z,noexecstack -Wformat -Wformat-security
LIBS ?= -lssl -lcrypto -lpthread -ldl
SRC := src/main.c src/config.c src/lifecycle.c src/net.c src/outq.c src/exec.c \
       src/files.c src/edit.c src/jobs.c src/update.c src/session.c \
       src/reconnect.c src/stats.c src/httpop.c src/pty.c src/xfer.c third_party/cJSON.c
LIB_SRC := $(filter-out src/main.c,$(SRC))
HDRS := $(wildcard src/*.h) third_party/cJSON.h
ARCH := $(shell uname -m)
ifeq ($(ARCH),x86_64)
SKU := linux-amd64
else ifeq ($(ARCH),amd64)
SKU := linux-amd64
else ifeq ($(ARCH),aarch64)
SKU := linux-arm64
else ifeq ($(ARCH),arm64)
SKU := linux-arm64
else
SKU := linux-$(ARCH)
endif
# The HTTP server only publishes this version's builds. Keep the flat paths
# for packaging and local use, never as evidence of a successful rebuild.
RELEASE := dist/$(VERSION)
BIN := $(RELEASE)/fuse-agent-$(SKU)

# Cross-build for linux-arm64. Requires gcc-aarch64-linux-gnu plus an
# aarch64 OpenSSL build; static crypto so the target only needs glibc.
#   make OPENSSL_ARM64=/path/to/ssl-arm64 linux-arm64
ARM64_CC ?= aarch64-linux-gnu-gcc

.PHONY: all dist clean test windows linux-arm64

all: $(BIN)
	ln -sfn $(VERSION)/$(notdir $(BIN)) dist/$(notdir $(BIN))

$(BIN): $(SRC) $(HDRS) VERSION Makefile
	mkdir -p $(RELEASE)
	$(CC) $(CFLAGS) $(HARDEN) $(CPPFLAGS) -o $@.tmp $(SRC) $(LIBS)
	@$(call glibc_check,$@.tmp)
	chmod 755 $@.tmp
	mv -f $@.tmp $@

dist: all linux-arm64 windows

linux-arm64:
	@test -n "$(strip $(OPENSSL_ARM64))" || { echo "Set OPENSSL_ARM64 to a trusted aarch64 OpenSSL build" >&2; exit 1; }
	mkdir -p $(RELEASE)
	$(ARM64_CC) $(CFLAGS) $(HARDEN) $(CPPFLAGS) -I$(OPENSSL_ARM64)/include \
	  -o $(RELEASE)/fuse-agent-linux-arm64.tmp $(SRC) \
	  $(OPENSSL_ARM64)/lib/libssl.a $(OPENSSL_ARM64)/lib/libcrypto.a -lpthread -ldl
	@$(call glibc_check,$(RELEASE)/fuse-agent-linux-arm64.tmp)
	chmod 755 $(RELEASE)/fuse-agent-linux-arm64.tmp
	mv -f $(RELEASE)/fuse-agent-linux-arm64.tmp $(RELEASE)/fuse-agent-linux-arm64
	ln -sfn $(VERSION)/fuse-agent-linux-arm64 dist/fuse-agent-linux-arm64

# Every Go connector, Windows and macOS: production's updater builds this
# target, so a new Go SKU belongs in windows/Makefile's dist.
windows:
	$(MAKE) -C windows dist DIST=../$(RELEASE) VERSION=$(VERSION)
	cd dist && for bin in $(VERSION)/fuse-agent-windows-*.exe $(VERSION)/fuse-agent-macos-*; do ln -sfn "$$bin" "$${bin##*/}" || exit 1; done

tests/test_expand_home: tests/test_expand_home.c
	$(CC) $(CFLAGS) -o $@ $<

tests/test_reconnect: tests/test_reconnect.c src/reconnect.c src/reconnect.h
	$(CC) $(CFLAGS) -Isrc -o $@ tests/test_reconnect.c src/reconnect.c

tests/test_files: tests/test_files.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -Wl,--wrap=ftell,--wrap=fsync -o $@ tests/test_files.c $(LIB_SRC) $(LIBS)

tests/test_lifecycle: tests/test_lifecycle.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_lifecycle.c $(LIB_SRC) $(LIBS)

tests/test_output_queue: tests/test_output_queue.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_output_queue.c $(LIB_SRC) $(LIBS)

tests/test_binary: tests/test_binary.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_binary.c $(LIB_SRC) $(LIBS)

tests/test_ws_frame: tests/test_ws_frame.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_ws_frame.c $(LIB_SRC) $(LIBS)

tests/test_exec_stream: tests/test_exec_stream.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_exec_stream.c $(LIB_SRC) $(LIBS)

tests/test_jobs_pool: tests/test_jobs_pool.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_jobs_pool.c $(LIB_SRC) $(LIBS)

tests/test_ws_tls: tests/test_ws_tls.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -DIO_TIMEOUT_MS=300 -o $@ tests/test_ws_tls.c $(LIB_SRC) $(LIBS)

tests/test_http: tests/test_http.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_http.c $(LIB_SRC) $(LIBS)

tests/test_stats: tests/test_stats.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_stats.c $(LIB_SRC) $(LIBS)

tests/test_httpop: tests/test_httpop.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_httpop.c $(LIB_SRC) $(LIBS)

tests/test_pty: tests/test_pty.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_pty.c $(LIB_SRC) $(LIBS)

tests/test_xfer: tests/test_xfer.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -Wl,--wrap=pwrite64 -o $@ tests/test_xfer.c $(LIB_SRC) $(LIBS)

tests/test_config: tests/test_config.c $(LIB_SRC) $(HDRS)
	$(CC) $(CFLAGS) $(CPPFLAGS) -o $@ tests/test_config.c $(LIB_SRC) $(LIBS)

test: tests/test_expand_home tests/test_reconnect tests/test_files tests/test_lifecycle tests/test_output_queue tests/test_binary tests/test_ws_frame tests/test_exec_stream tests/test_jobs_pool tests/test_ws_tls tests/test_http tests/test_stats tests/test_httpop tests/test_pty tests/test_xfer tests/test_config
	tests/test_expand_home
	tests/test_reconnect
	tests/test_files
	tests/test_lifecycle
	tests/test_output_queue
	tests/test_binary
	tests/test_ws_frame
	tests/test_exec_stream
	tests/test_jobs_pool
	tests/test_ws_tls
	tests/test_http
	tests/test_stats
	tests/test_httpop
	tests/test_pty
	tests/test_xfer
	tests/test_config

clean:
	rm -f dist/fuse-agent-* dist/[0-9]*.[0-9]*.[0-9]*/fuse-agent-* tests/test_expand_home tests/test_reconnect tests/test_files tests/test_lifecycle \
	  tests/test_output_queue tests/test_binary tests/test_ws_frame tests/test_exec_stream tests/test_jobs_pool tests/test_ws_tls tests/test_http tests/test_stats tests/test_httpop tests/test_pty tests/test_xfer tests/test_config
