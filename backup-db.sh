#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
if [ "${1:-}" = --docker ]; then
  shift
  BACKUP_DIR="${FUSE_BACKUP_DIR:-${1:-backups}}"
  mkdir -p -m 700 -- "$BACKUP_DIR"
  dest="$(cd -- "$BACKUP_DIR" && pwd -P)"
  # Use the service image and private database network, but persist the dump
  # directly on the host, owned by the caller. Never run the app entrypoint.
  target="$(docker compose run --rm --no-deps -T --user "$(id -u):$(id -g)" \
    -v "$dest:/backups" -e "FUSE_BACKUP_RETAIN_DB=${FUSE_BACKUP_RETAIN_DB:-14}" \
    fuse python -m scripts.backup_mariadb /backups)"
  printf '%s/%s\n' "$dest" "${target##*/}"
  exit 0
fi
BACKUP_DIR="${FUSE_BACKUP_DIR:-${1:-backups}}"
exec "$ROOT/venv/bin/python" -m scripts.backup_mariadb "$BACKUP_DIR"
