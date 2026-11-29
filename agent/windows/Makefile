VERSION := $(shell cat ../VERSION)
GO ?= go
export CGO_ENABLED=0
LDFLAGS = -s -w -X main.version=$(VERSION)
DIST := ../dist

.PHONY: test dist windows macos clean

test:
	$(GO) test ./...

dist: windows macos

windows:
	mkdir -p $(DIST)
	GOOS=windows GOARCH=amd64 $(GO) build -ldflags "-H=windowsgui $(LDFLAGS)" -o $(DIST)/fuse-agent-windows-amd64.exe .
	GOOS=windows GOARCH=arm64 $(GO) build -ldflags "-H=windowsgui $(LDFLAGS)" -o $(DIST)/fuse-agent-windows-arm64.exe .

macos:
	mkdir -p $(DIST)
	GOOS=darwin GOARCH=amd64 $(GO) build -ldflags "$(LDFLAGS)" -o $(DIST)/fuse-agent-macos-amd64 .
	GOOS=darwin GOARCH=arm64 $(GO) build -ldflags "$(LDFLAGS)" -o $(DIST)/fuse-agent-macos-arm64 .

clean:
	rm -f $(DIST)/fuse-agent-windows-*.exe $(DIST)/fuse-agent-macos-*
