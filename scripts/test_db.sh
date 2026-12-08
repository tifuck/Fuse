#!/bin/bash
# The test database server (tests/README.md): a MariaDB of its own whose data
# lives in RAM (/dev/shm), so the schemas tests build load in milliseconds
# instead of the seconds every CREATE TABLE costs on this host's disks.
#
#   scripts/test_db.sh <credentials file>
#
# scripts/test_sandbox.sh runs it as root, under the test lock, before every
# run. It
#   - starts the server as the transient unit fuse-test-db when it is not
#     running (after a reboot it starts over empty);
#   - sets the test account from the credentials file (FUSE_FIXTURE_DB_USER,
#     FUSE_FIXTURE_DB_PASSWORD), with the grants tests/mariadb_fixture.py names;
#   - refreshes its copy of the source schema (DATABASE_URL's, fuse_dev): the
#     real schema's structure and migration markers, no rows.
# It only ever holds test data: losing it costs one rebuild.
set -euo pipefail
TEST_DB_UNIT=fuse-test-db
TEST_DB_DATA=/dev/shm/fuse-test-db
TEST_DB_SOCKET=/run/fuse-test-db/mysqld.sock
TEST_DB_PORT=3307
MAIN_SOCKET=/run/mysqld/mysqld.sock

die() { echo "test db: $*" >&2; exit 2; }
credentials=${1:?usage: scripts/test_db.sh <credentials file>}
setting() { sed -n "s/^$1=//p" "$credentials" | tail -n 1; }
user=$(setting FUSE_FIXTURE_DB_USER) password=$(setting FUSE_FIXTURE_DB_PASSWORD) url=$(setting DATABASE_URL)
user=${user:-fuse_test}
source=${url##*/}; source=${source%%\?*}
[[ "$user" =~ ^[A-Za-z0-9_]+$ ]] || die "unexpected FUSE_FIXTURE_DB_USER"
[[ "$source" =~ ^[A-Za-z0-9_]+$ ]] && [ "$source" != fuse_live ] || die "unexpected source schema in DATABASE_URL"

testdb() { mariadb --no-defaults --protocol=socket --socket="$TEST_DB_SOCKET" -uroot "$@"; }

if ! systemctl is-active -q "$TEST_DB_UNIT"; then
  systemctl reset-failed "$TEST_DB_UNIT" 2>/dev/null || true
  if [ ! -d "$TEST_DB_DATA/mysql" ]; then
    rm -rf -- /dev/shm/fuse-test-db  # a half-made data dir of this script
    install -d -o mysql -g mysql -m 0700 "$TEST_DB_DATA"
    mariadb-install-db --no-defaults --datadir="$TEST_DB_DATA" --user=mysql \
      --auth-root-authentication-method=socket --skip-test-db > /dev/null
  fi
  systemd-run --quiet --unit="$TEST_DB_UNIT" -p User=mysql -p Group=mysql \
    -p RuntimeDirectory=fuse-test-db -p RuntimeDirectoryMode=0755 \
    -- /usr/sbin/mariadbd --no-defaults --datadir="$TEST_DB_DATA" --socket="$TEST_DB_SOCKET" \
      --pid-file=/run/fuse-test-db/mysqld.pid --port="$TEST_DB_PORT" --bind-address=127.0.0.1 \
      --skip-name-resolve --character-set-server=utf8mb4 --collation-server=utf8mb4_general_ci \
      --max-connections=400 --innodb-buffer-pool-size=256M --innodb-log-file-size=64M
  for _ in $(seq 300); do
    testdb -e 'SELECT 1' > /dev/null 2>&1 && break
    systemctl is-active -q "$TEST_DB_UNIT" || { journalctl -u "$TEST_DB_UNIT" -n 20 --no-pager >&2; die "the server did not start"; }
    sleep 0.1
  done
fi
# Everything below drops and rewrites: only on the server whose data is in RAM.
[ "$(testdb -N -e 'SELECT @@datadir')" = "$TEST_DB_DATA/" ] || die "$TEST_DB_SOCKET is not the test server"

sql_string() { local s=${1//\\/\\\\}; printf "'%s'" "${s//\'/\\\'}"; }
pw=$(sql_string "$password")
testdb <<SQL
CREATE USER IF NOT EXISTS '$user'@'localhost' IDENTIFIED BY $pw;
CREATE USER IF NOT EXISTS '$user'@'127.0.0.1' IDENTIFIED BY $pw;
ALTER USER '$user'@'localhost' IDENTIFIED BY $pw;
ALTER USER '$user'@'127.0.0.1' IDENTIFIED BY $pw;
GRANT ALL ON \`fuse\\_fixture\\_%\`.* TO '$user'@'localhost', '$user'@'127.0.0.1';
GRANT SELECT ON \`$source\`.* TO '$user'@'localhost', '$user'@'127.0.0.1';
DROP DATABASE IF EXISTS \`$source\`;
CREATE DATABASE \`$source\`;
SQL

# The source's structure and migration markers. Leaves out the rows a dev
# instance writes at every start (deployed:<sha>, upgrade:health): they would
# change the fixture schemas' digest and rebuild them for nothing.
main_dump() { mariadb-dump --no-defaults --protocol=socket --socket="$MAIN_SOCKET" -uroot --single-transaction "$@"; }
{
  main_dump --no-data --skip-triggers "$source"
  main_dump --no-create-info --skip-triggers "$source" schema_meta \
    --where="\`key\` NOT LIKE 'deployed:%' AND \`key\` <> 'upgrade:health'"
} | testdb "$source"
