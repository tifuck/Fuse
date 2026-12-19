#!/usr/bin/env bash
set -euo pipefail

FUSE_HOME="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$FUSE_HOME"

ASSUME_YES=0
WANT_SERVICE=1
DOCKER=0
DB_URL_ARG=""
PRINT_UNIT=""
FORCE_UNIT=0
SERVICE_INSTALLED=0
SERVICE_MODE=""
DOMAIN=""
USE_CADDY=1

say()  { printf '\n=== %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[[ "$FUSE_HOME" =~ ^/[a-zA-Z0-9_./-]+$ ]] || die "Install path contains unsupported systemd characters; use letters, digits, /, _, . or -."

usage() {
  cat <<'USAGE'
Usage: ./install.sh [options]

Sets up Fuse end to end in this directory:
  - Python virtual environment (venv/) + pip dependencies
  - .env (secrets) with a freshly generated APP_SECRET and config.env (settings);
    existing values are never changed
  - MariaDB: as root with no DATABASE_URL yet, a local server, database and
    user (installs mariadb-server if missing); then Fuse's tables are created
  - Self-signed TLS certificate in certs/ (existing certs are kept)
  - fuse-agent connector binaries in agent/dist/ (needs gcc + libssl-dev; Go for Windows and macOS)
  - Optional systemd service (asks; root gets a system unit,
    non-root gets a user unit with lingering enabled)
  - Optional domain (asks): sets PUBLIC_BASE_URL, which the Machines page uses
    in the connector install line, and gets it a Let's Encrypt certificate
    through Caddy

Options:
  -y, --yes          Non-interactive: accept all defaults (installs the service)
  --domain NAME      Serve Fuse at https://NAME (DNS must point at this server)
  --no-caddy         With --domain: you run the reverse proxy and certificate
                     yourself; point it at https://127.0.0.1:8088
  --database-url URL Use this existing, empty MariaDB database
                     (mysql://user:password@host:3306/database) instead of a local one
  --docker           Run Fuse and MariaDB with Docker Compose instead
  --no-service       Skip the systemd service entirely
  --force-unit       Overwrite an existing fuse.service that points at a
                     different directory (e.g. reclaiming a stale unit)
  --print-unit MODE  Print the generated unit file and exit (MODE: system|user)
  -h, --help         Show this help
USAGE
}

ask() {
  [ "$ASSUME_YES" -eq 1 ] && return 0
  [ ! -t 0 ] && return 0
  local reply
  read -r -p "$1" reply || true
  case "${reply:-y}" in
    [nN]|[nN][oO]) return 1 ;;
    *) return 0 ;;
  esac
}

gen_unit() {
  local mode="$1" wantedby sandbox
  if [ "$mode" = "user" ]; then
    wantedby="default.target"
    sandbox="NoNewPrivileges=true"
  else
    wantedby="multi-user.target"
    # Root stays for run_code's worker (app/code_worker.py: network namespace,
    # empty root, uid drop) and the signals to it; no other root powers.
    sandbox="NoNewPrivileges=true
CapabilityBoundingSet=CAP_SYS_ADMIN CAP_SYS_CHROOT CAP_SETUID CAP_SETGID CAP_KILL CAP_DAC_READ_SEARCH CAP_NET_BIND_SERVICE
RestrictNamespaces=net
PrivateTmp=true
ProtectSystem=strict
ProtectHome=false
ReadWritePaths=$FUSE_HOME/data
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
LockPersonality=true"
  fi
  cat <<UNIT
[Unit]
Description=Fuse OpenAI-compatible router and dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$FUSE_HOME
EnvironmentFile=-$FUSE_HOME/config.env
EnvironmentFile=$FUSE_HOME/.env
ExecStart=$FUSE_HOME/start.sh
Restart=on-failure
RestartSec=3
# 78: scripts/upgrade_db.py refused a change a restart cannot fix.
RestartPreventExitStatus=78
TimeoutStopSec=20
StandardOutput=journal
StandardError=journal
SyslogIdentifier=fuse
$sandbox

[Install]
WantedBy=$wantedby
UNIT
}

guard_existing_unit() {
  # Running this installer from one tree must not silently capture another
  # deployment's service (e.g. a dev worktree rewriting production's unit).
  local unit="$1" root
  [ -f "$unit" ] || return 0
  root="$(grep -E '^WorkingDirectory=' "$unit" | tail -1 | cut -d= -f2-)"
  if [ -n "$root" ] && [ "$root" != "$FUSE_HOME" ]; then
    [ "$FORCE_UNIT" -eq 1 ] || die "$unit already points at $root; pass --force-unit to move it to $FUSE_HOME"
    warn "overwriting $unit (it pointed at $root)"
  fi
}

apt_install() {
  command -v apt-get >/dev/null 2>&1 || return 1
  [ "$(id -u)" -eq 0 ] || return 1
  apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@"
}

env_db_url() { grep -E '^DATABASE_URL=mysql://' .env | tail -1 | cut -d= -f2- || true; }
# Settings live in config.env, secrets in .env; .env wins, as in app/config.py.
env_get() { cat config.env .env 2>/dev/null | grep -E "^$1=" | tail -1 | cut -d= -f2- || true; }
write_config_env() {
  [ -f config.env ] && return 0
  cat > config.env <<EOF
# Non-secret settings (see config.env.example). Secrets stay in .env.
HOST=0.0.0.0
PORT=8088

# Public HTTPS URL of this box (required for fuse-agent connector installs):
#PUBLIC_BASE_URL=https://your-host.example.com
#TRUSTED_HOSTS=
#FORWARDED_ALLOW_IPS=127.0.0.1
EOF
  echo "generated config.env"
}
port_busy() { ss -Hltn "sport = :$1" 2>/dev/null | grep -q .; }

# Connectors download from PUBLIC_BASE_URL and verify its certificate, so the
# Machines page can only offer an install line once Fuse has a domain with a
# trusted certificate.
choose_domain() {
  local current
  current="$(env_get PUBLIC_BASE_URL)"
  if [ -n "$current" ]; then
    echo "public URL: $current"
    [ -n "$DOMAIN" ] || return 0
    [ "${current%/}" = "https://$DOMAIN" ] || die "PUBLIC_BASE_URL already differs; edit it before changing --domain"
    # A failed install can leave the URL set before Caddy is configured.
  fi
  if [ -z "$DOMAIN" ] && [ "$ASSUME_YES" -eq 0 ] && [ -t 0 ]; then
    printf '\nMachines connect to Fuse through a domain with a trusted HTTPS certificate.\n'
    printf 'Point its DNS at this server first. Leave blank to skip (re-run with --domain later).\n'
    read -r -p "Domain (e.g. fuse.example.com): " DOMAIN || true
    DOMAIN="${DOMAIN#http://}"; DOMAIN="${DOMAIN#https://}"; DOMAIN="${DOMAIN%%/*}"
    if [ -n "$DOMAIN" ] && ! ask "Get a free Let's Encrypt certificate for it with Caddy (needs ports 80 and 443)? [Y/n] "; then
      USE_CADDY=0
    fi
  fi
  if [ -z "$DOMAIN" ]; then
    echo "no domain: the dashboard works by IP, but machines cannot install the connector until PUBLIC_BASE_URL is set"
    return 0
  fi
  [[ "$DOMAIN" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]+)?$ ]] || die "invalid domain: $DOMAIN"
  if [ "$DOCKER" -eq 1 ] && [ "$USE_CADDY" -eq 1 ] && [[ "$DOMAIN" == *:* && "$DOMAIN" != *:443 ]]; then
    die "Docker Caddy publishes HTTPS on port 443 only. Use --no-caddy for a custom domain port."
  fi
  getent hosts "${DOMAIN%%:*}" >/dev/null 2>&1 || warn "$DOMAIN does not resolve yet; point its DNS at this server"
  if [ -z "$current" ]; then
    printf '\nPUBLIC_BASE_URL=https://%s\n' "$DOMAIN" >> config.env
    echo "set PUBLIC_BASE_URL=https://$DOMAIN (used in the connector install line)"
  fi
}

# A quarter of the RAM in MB, at least 128.
buffer_pool_mb() {
  awk '/^MemTotal:/ { mb = int($2 / 4096); print (mb < 128 ? 128 : mb) }' /proc/meminfo
}

caddy_site() {
  cat <<EOF
$DOMAIN {
	reverse_proxy https://127.0.0.1:$1 {
		# Caddy 2.11+ sends an HTTPS upstream its own address as Host; Fuse
		# needs the browser's for its same-origin checks.
		header_up Host {hostport}
		transport http {
			tls_insecure_skip_verify
		}
	}
}
EOF
}

# Caddy proxies from 127.0.0.1, which the unit already trusts for
# X-Forwarded-For, so rate limits still see each client's own address.
setup_caddy() {
  local port="$1"
  if command -v caddy >/dev/null 2>&1 || [ -f /etc/caddy/Caddyfile ]; then
    if caddy_site "$port" | cmp -s - /etc/caddy/Caddyfile; then
      systemctl reload-or-restart caddy
      return 0
    fi
    warn "Existing Caddy setup left alone. Check this site in /etc/caddy/Caddyfile and reload Caddy:"
    caddy_site "$port"
    return 0
  fi
  if port_busy 80 || port_busy 443; then
    warn "ports 80/443 are already in use; point your web server for $DOMAIN at https://127.0.0.1:$port"
    return 0
  fi
  if ! apt_install caddy; then
    warn "could not install Caddy (needs root and apt); proxy $DOMAIN to https://127.0.0.1:$port with a trusted certificate"
    return 0
  fi
  caddy_site "$port" > /etc/caddy/Caddyfile
  systemctl reload-or-restart caddy
  echo "Caddy serves https://$DOMAIN (the certificate is issued on the first request)"
}

set_env_db_url() {
  printf '\nDATABASE_URL=%s\n' "$1" >> .env
}

provision_local_mariadb() {
  [ "$(id -u)" -eq 0 ] || die "no DATABASE_URL in .env. Run as root to set up a local MariaDB, or create an empty MariaDB database and re-run with --database-url mysql://user:password@host:3306/database"
  if ! command -v mariadb >/dev/null 2>&1; then
    ask "MariaDB is not installed. Install mariadb-server with apt? [Y/n] " \
      || die "Fuse needs MariaDB; install it or pass --database-url"
    apt_install mariadb-server || die "could not install mariadb-server; install MariaDB 10.11+ and re-run"
    # glibc otherwise keeps each connection thread's freed packet and blob
    # buffers (tens of MB per chat transcript) resident until MariaDB restarts.
    mkdir -p /etc/systemd/system/mariadb.service.d
    printf '[Service]\nEnvironment=GLIBC_TUNABLES=glibc.malloc.arena_max=2:glibc.malloc.mmap_threshold=1048576\n' \
      > /etc/systemd/system/mariadb.service.d/malloc.conf
    # MariaDB's defaults suit a tiny database (README: Database tuning). Only
    # for a server this script installed; an existing one keeps its config.
    if [ -d /etc/mysql/mariadb.conf.d ]; then
      pool_mb=$(buffer_pool_mb)
      printf '[mariadb]\ninnodb_flush_log_at_trx_commit = 1\ninnodb_buffer_pool_size = %sM\ninnodb_log_file_size = 512M\ninnodb_log_buffer_size = 64M\nmax_allowed_packet = 256M\n' \
        "$pool_mb" > /etc/mysql/mariadb.conf.d/90-fuse.cnf
    fi
    systemctl daemon-reload
    systemctl restart mariadb || die "could not restart MariaDB with the new settings"
    systemctl enable --now mariadb || die "could not enable MariaDB"
  fi
  mariadb -e 'SELECT 1' >/dev/null 2>&1 \
    || die "cannot reach the local MariaDB as root over its socket; start it (systemctl start mariadb) or pass --database-url"
  # Never adopt or reset an existing database or account: either may belong
  # to another install on this server.
  [ -z "$(mariadb -N -e "SHOW DATABASES LIKE 'fuse'")" ] \
    || die "MariaDB already has a 'fuse' database; pass --database-url to use it (it must be empty or a Fuse schema)"
  [ "$(mariadb -N -e "SELECT COUNT(*) FROM mysql.user WHERE user='fuse'")" = "0" ] \
    || die "MariaDB already has a 'fuse' user; pass --database-url with its credentials"
  local pass
  pass="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
  mariadb <<SQL
CREATE DATABASE \`fuse\` CHARACTER SET utf8mb4 COLLATE utf8mb4_nopad_bin;
CREATE USER 'fuse'@'localhost' IDENTIFIED BY '$pass';
CREATE USER 'fuse'@'127.0.0.1' IDENTIFIED BY '$pass';
GRANT ALL ON \`fuse\`.* TO 'fuse'@'localhost', 'fuse'@'127.0.0.1';
SQL
  set_env_db_url "mysql://fuse:$pass@127.0.0.1:3306/fuse"
  echo "created MariaDB database 'fuse' and user 'fuse' (password stored in .env)"
}

# Probe Fuse itself, not just the service manager. The local certificate is
# self-signed; never send the probe or credentials to the public URL.
wait_ready() {
  local port="$1"
  shift
  "$@" - "$port" "$(env_get PUBLIC_BASE_URL)" "$(env_get TRUSTED_HOSTS)" <<'PY'
import http.client, json, ssl, sys, time
from urllib.parse import urlsplit

host = urlsplit(sys.argv[2]).hostname or sys.argv[3].split(',')[0].strip() or 'localhost'
deadline = time.monotonic() + 120
while time.monotonic() < deadline:
    conn = http.client.HTTPSConnection('127.0.0.1', int(sys.argv[1]), timeout=3, context=ssl._create_unverified_context())
    try:
        conn.request('GET', '/v1/health', headers={'Host': host})
        response = conn.getresponse()
        if response.status == 200 and json.load(response).get('ok') is True:
            sys.exit(0)
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        conn.close()
    time.sleep(1)
sys.exit('Fuse did not become healthy within 120 seconds')
PY
}

install_docker() {
  command -v docker >/dev/null 2>&1 || die "docker is required: https://docs.docker.com/engine/install/"
  docker compose version >/dev/null 2>&1 || die "the Docker Compose plugin is required (docker compose)"
  if [ ! -f .env ]; then
    old_umask="$(umask)"
    umask 077
    cat > .env <<EOF
APP_SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')
# Password of the bundled MariaDB's 'fuse' user (hex only: it is embedded in a URL).
DB_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
# Host port to publish (the container always listens on 8088).
PORT=8088
EOF
    umask "$old_umask"
    echo "generated .env with a fresh APP_SECRET and DB_PASSWORD (chmod 600)"
  else
    echo "existing .env kept"
  fi
  if ! grep -q '^DB_BUFFER_POOL=' .env; then
    printf '\n# MariaDB buffer pool: a quarter of the RAM (README: Database tuning).\nDB_BUFFER_POOL=%sM\n' "$(buffer_pool_mb)" >> .env
  fi
  grep -qE '^DB_PASSWORD=[0-9a-fA-F]+$' .env \
    || die ".env needs DB_PASSWORD=<hex> for the bundled MariaDB (e.g. python3 -c 'import secrets; print(secrets.token_hex(24))')"
  PORT_VALUE="$(env_get PORT)"
  choose_domain
  if [ -n "$DOMAIN" ] && [ "$USE_CADDY" -eq 1 ]; then
    if [ "$(env_get COMPOSE_FILE)" = docker-compose.yml:docker-compose.caddy.yml ]; then
      [ "$(env_get FUSE_DOMAIN)" = "${DOMAIN%%:*}" ] || die "FUSE_DOMAIN differs; check the Compose settings in .env"
    elif [ -n "$(env_get COMPOSE_FILE)" ]; then
      die "custom COMPOSE_FILE: configure Caddy manually or use --no-caddy"
    elif port_busy 80 || port_busy 443; then
      warn "ports 80/443 are in use, so the bundled Caddy stays off; point your web server for $DOMAIN at https://127.0.0.1:${PORT_VALUE:-8088}"
    else
      # docker compose reads COMPOSE_FILE from .env, so plain
      # `docker compose ...` commands keep including Caddy.
      printf '\nFUSE_DOMAIN=%s\nCOMPOSE_FILE=docker-compose.yml:docker-compose.caddy.yml\n' "${DOMAIN%%:*}" >> .env
    fi
  elif [ -n "$DOMAIN" ]; then
    echo "point your reverse proxy for $DOMAIN at https://127.0.0.1:${PORT_VALUE:-8088} and set FORWARDED_ALLOW_IPS in config.env to the address Fuse sees it from"
  fi
  docker compose up -d --build
  wait_ready 8088 docker compose exec -T fuse python || die "check docker compose logs fuse"
  printf '\nFuse is ready in Docker.\n'
  [ -z "$(env_get PUBLIC_BASE_URL)" ] || printf '  URL:     %s\n' "$(env_get PUBLIC_BASE_URL)"
  printf '  Local:   https://localhost:%s  (self-signed cert: expect a browser warning)\n' "${PORT_VALUE:-8088}"
  printf '  Logs:    docker compose logs -f fuse\n'
  printf '  Update:  git pull && docker compose up -d --build\n'
  printf '\nThe first account registered becomes the admin. Registering it needs the one-time setup\n'
  printf 'token from docker compose exec fuse cat data/setup-token\n'
}

install_system_service() {
  local unit=/etc/systemd/system/fuse.service
  guard_existing_unit "$unit"
  gen_unit system > "$unit"
  systemctl daemon-reload
  systemctl enable fuse >/dev/null 2>&1
  systemctl restart fuse
  SERVICE_INSTALLED=1
  SERVICE_MODE=system
}

install_user_service() {
  if ! systemctl --user show-environment >/dev/null 2>&1; then
    warn "systemd user session is not available (no user bus)"
    warn "log in again, or run: export XDG_RUNTIME_DIR=/run/user/$(id -u)"
    warn "skipping service install; you can start Fuse with ./start.sh"
    return 0
  fi
  mkdir -p "$HOME/.config/systemd/user"
  guard_existing_unit "$HOME/.config/systemd/user/fuse.service"
  gen_unit user > "$HOME/.config/systemd/user/fuse.service"
  systemctl --user daemon-reload
  systemctl --user enable fuse >/dev/null 2>&1
  systemctl --user restart fuse
  loginctl enable-linger "$(id -un)" 2>/dev/null \
    || warn "could not enable lingering; for boot-time start run: sudo loginctl enable-linger $(id -un)"
  SERVICE_INSTALLED=1
  SERVICE_MODE=user
}

while [ $# -gt 0 ]; do
  case "$1" in
    -y|--yes) ASSUME_YES=1 ;;
    --no-service) WANT_SERVICE=0 ;;
    --docker) DOCKER=1 ;;
    --database-url)
      shift
      DB_URL_ARG="${1:-}"
      [[ "$DB_URL_ARG" == mysql://* ]] || die "--database-url requires mysql://user:password@host:3306/database"
      ;;
    --force-unit) FORCE_UNIT=1 ;;
    --print-unit)
      shift
      PRINT_UNIT="${1:-}"
      case "$PRINT_UNIT" in system|user) ;; *) die "--print-unit requires system|user" ;; esac
      ;;
    --domain)
      shift
      DOMAIN="${1:-}"
      DOMAIN="${DOMAIN#http://}"; DOMAIN="${DOMAIN#https://}"; DOMAIN="${DOMAIN%%/*}"
      [ -n "$DOMAIN" ] || die "--domain requires a name, e.g. --domain fuse.example.com"
      ;;
    --no-caddy) USE_CADDY=0 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (see --help)" ;;
  esac
  shift
done

if [ -n "$PRINT_UNIT" ]; then
  gen_unit "$PRINT_UNIT"
  exit 0
fi

printf 'Fuse installer\n'
printf '  directory: %s\n' "$FUSE_HOME"
printf '  user:      %s (uid %s)\n' "$(id -un)" "$(id -u)"

if [ "$DOCKER" -eq 1 ]; then
  install_docker
  exit 0
fi

command -v python3 >/dev/null 2>&1 || die "python3 is required"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || die "python3 >= 3.11 required (found $(python3 -V 2>&1))"

say "Step 1/8: Configuration"
if [ ! -f .env ]; then
  APP_SECRET_VALUE="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
  old_umask="$(umask)"
  umask 077
  cat > .env <<EOF
# Secrets only (see .env.example); settings go in config.env.
APP_SECRET=$APP_SECRET_VALUE
#OPENAI_AUTH_PROXY=
EOF
  umask "$old_umask"
  echo "generated .env with a fresh random APP_SECRET (chmod 600)"
else
  echo "existing .env kept"
fi
write_config_env
choose_domain

say "Step 2/8: Python virtual environment"
if [ ! -x venv/bin/python ]; then
  if ! python3 -m venv venv; then
    warn "python3 -m venv failed (python3-venv package missing?)"
    if apt_install python3-venv; then
      python3 -m venv venv
    else
      die "install python3-venv (e.g. sudo apt-get install python3-venv) and re-run"
    fi
  fi
  echo "created venv/"
else
  echo "venv/ already exists, reusing"
fi

say "Step 3/8: Python dependencies"
venv/bin/pip install --disable-pip-version-check --upgrade pip
venv/bin/pip install --disable-pip-version-check -r requirements.txt

say "Step 4/8: Database"
if [ -n "$DB_URL_ARG" ]; then
  current="$(env_db_url)"
  if [ -z "$current" ]; then
    set_env_db_url "$DB_URL_ARG"
  elif [ "$current" != "$DB_URL_ARG" ]; then
    die ".env already sets a different DATABASE_URL; edit .env instead of passing --database-url"
  fi
elif [ -z "$(env_db_url)" ]; then
  provision_local_mariadb
fi
venv/bin/python -m scripts.upgrade_db

say "Step 5/8: TLS certificate"
if [ -f certs/server.crt ] && [ -f certs/server.key ]; then
  echo "existing certs kept"
else
  if ! command -v openssl >/dev/null 2>&1; then
    apt_install openssl || die "openssl is required to create the TLS certificate"
  fi
  mkdir -p certs
  old_umask="$(umask)"
  umask 077
  openssl req -x509 -newkey rsa:2048 -sha256 -days 825 -nodes \
    -keyout certs/server.key -out certs/server.crt \
    -subj "/CN=fuse" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" >/dev/null 2>&1
  umask "$old_umask"
  echo "generated self-signed certificate (certs/server.crt)"
fi
mkdir -p data/desktop-releases

say "Step 6/8: Connector binaries"
# Machines connect through fuse-agent; the dashboard serves it from agent/dist.
if ! { command -v make && command -v gcc && [ -f /usr/include/openssl/ssl.h ]; } >/dev/null 2>&1; then
  ask "Building the Linux connector needs make, gcc and libssl-dev. Install them with apt? [Y/n] " \
    && apt_install make gcc libc6-dev libssl-dev >/dev/null || true
fi
make -s -C agent || die "Linux connector build failed (needs make, gcc, libssl-dev); see the build output above"
echo "built the Linux connector in agent/dist/"
if command -v go >/dev/null 2>&1; then
  make -s -C agent windows || die "Windows and macOS connector build failed (needs Go 1.25+); see the build output above"
  echo "built the Windows and macOS connectors in agent/dist/"
else
  warn "Go not found: skipping Windows and macOS connectors (install Go 1.25+ and run make -C agent windows)"
fi

say "Step 7/8: Service"
if [ "$WANT_SERVICE" -eq 1 ]; then
  if ask "Install Fuse as a systemd service for user '$(id -un)'? [Y/n] "; then
    if [ "$(id -u)" -eq 0 ]; then
      install_system_service
    else
      install_user_service
    fi
  else
    echo "skipped service setup"
  fi
fi

PORT_VALUE="$(env_get PORT)"
PORT_VALUE="${PORT_VALUE:-8088}"

say "Step 8/8: Domain and HTTPS"
if [ -z "$DOMAIN" ]; then
  echo "no new domain to set up"
elif [ "$USE_CADDY" -eq 1 ]; then
  setup_caddy "$PORT_VALUE"
else
  echo "point your reverse proxy for $DOMAIN at https://127.0.0.1:$PORT_VALUE (it needs a trusted certificate)"
fi

ADDR="$(hostname -I 2>/dev/null | awk '{print $1}')"
[ -n "$ADDR" ] || ADDR="$(hostname 2>/dev/null || echo localhost)"

if [ "$SERVICE_INSTALLED" -eq 1 ]; then
  scope=()
  [ "$SERVICE_MODE" = system ] || scope=(--user)
  wait_ready "$PORT_VALUE" venv/bin/python && systemctl "${scope[@]}" is-active --quiet fuse \
    || die "Fuse is not ready; check journalctl ${scope[*]} -u fuse -n 30 --no-pager"
fi

printf '\n'
printf 'Fuse is set up.\n'
if [ "$SERVICE_INSTALLED" -eq 1 ]; then
  if [ "$SERVICE_MODE" = "system" ]; then
    printf '  Logs:      journalctl -u fuse -f\n'
    printf '  Restart:   systemctl restart fuse\n'
  else
    printf '  Logs:      journalctl --user -u fuse -f\n'
    printf '  Restart:   systemctl --user restart fuse\n'
  fi
else
  printf '  Start it manually with:\n'
  printf '    ./start.sh\n'
fi
[ -z "$(env_get PUBLIC_BASE_URL)" ] || printf '  URL:       %s\n' "$(env_get PUBLIC_BASE_URL)"
printf '  Direct:    https://%s:%s  (self-signed cert: expect a browser warning)\n' "$ADDR" "$PORT_VALUE"
printf '  Config:    %s/config.env (secrets: .env)\n' "$FUSE_HOME"
printf '  Data:      %s/data\n' "$FUSE_HOME"
printf '\n'
printf 'The first account registered becomes the admin. Registering it needs the one-time setup\n'
printf 'token in %s/data/setup-token (removed once used).\n' "$FUSE_HOME"
