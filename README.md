<div align="center">

<img src="static/icon.svg" alt="Fuse" width="88">

# Fuse

### Every model behind one API, and an agent that works on your machines.

A self-hosted LLM router and workspace for you and your team.<br>
One OpenAI-compatible endpoint, a chat that searches the web and writes code on your servers.

[![License: MIT](https://img.shields.io/badge/license-MIT-1E293B)](LICENSE)
![Self-hosted](https://img.shields.io/badge/self--hosted-yes-A5D8FF)
![Python](https://img.shields.io/badge/python-3.11+-3776AB?logo=python&logoColor=white)
![MariaDB](https://img.shields.io/badge/MariaDB-10.11+-003545?logo=mariadb&logoColor=white)
![Docker](https://img.shields.io/badge/docker-ready-2496ED?logo=docker&logoColor=white)

[**Install**](#install) ·
[Features](#features) ·
[Configuration](#configuration) ·
[Development](docs/development.md)

<br>

<img src="docs/screenshots/hero.png" alt="Fuse Desktop view with sessions grouped by project and an expanded code diff for a faster activity feed" width="900">

</div>

<br>

**Fuse** gives every user an OpenAI-compatible API (`/v1/chat/completions`,
`/v1/models`) that routes to whichever model backends your site has, plus a
web dashboard with a chat that uses tools, searches the web and runs as a
coding agent on your own machines.

Install it once and the first account becomes the admin. Invite your team, add
model sources, and everyone gets their own keys, chats and machines.

<table>
<tr>
<td width="33%" valign="top">

**🔀 One API for every model**<br>
OpenAI-compatible `/v1` with per-user keys, usage tracking and per-model
pricing.

</td>
<td width="33%" valign="top">

**🤝 Shared subscriptions**<br>
Pool Grok, ChatGPT, Claude, GLM, Kimi, Cursor and more. Each owner decides
who may use their account.

</td>
<td width="33%" valign="top">

**🖥️ Coding agent**<br>
Works on your Linux, macOS and Windows machines through an outbound-only connector
or SSH, and asks before it acts. Bulk work runs as sandboxed JavaScript
(`run_code`), so only the results reach the model.

</td>
</tr>
<tr>
<td valign="top">

**🔎 Web search built in**<br>
Searches and reads pages with no search API key, only through the machines
each user picks, so the server's own IP stays out of it. Each machine learns
which engines (DuckDuckGo, Bing, Yahoo, Google, Mojeek, ...) answer from its
IP and asks the best of them.

</td>
<td valign="top">

**🧵 Subagents and jobs**<br>
Delegates work to subagents, runs background commands and monitors, and
compacts long chats on its own.

</td>
<td valign="top">

**📄 Artifacts**<br>
Live HTML or Markdown pages beside the chat, versioned and shareable by
link.

</td>
</tr>
<tr>
<td valign="top">

**🧩 Skills and memory**<br>
Install skills from GitHub or skills.sh, or write your own. Opt-in memory
across chats.

</td>
<td valign="top">

**⏰ Scheduled tasks**<br>
Prompts that run on a clock in a chat or project, with push notifications
when they finish.

</td>
<td valign="top">

**📱 Phone and desktop**<br>
Installable web app, a desktop app, and live sync across tabs and devices.

</td>
</tr>
</table>

---

## Features

### Three views, one agent

Switch views under **Appearance › Layout**. **Desktop**, shown at the top,
groups sessions by project and includes an inspector.

**Console** keeps commands, diffs and results inline in a terminal-style chat.

<img src="docs/screenshots/view-console.png" alt="Fuse Console view with pinned chats, an inline diff and a table comparing query counts and latency before and after the edit" width="100%">

**Tail** shows one line per tool call. Select a call to see its output in the side pane.

<img src="docs/screenshots/view-tail.png" alt="Fuse Tail view with one line per call and the code diff in the side pane" width="100%">

### Chat backups

In **Settings › Chat backups**, download a ZIP of your saved personal and
project chats, including archived chats and remaining message attachments.
Keep the original ZIP private: it contains readable JSON, not encrypted data.
`manifest.json` lists the format version and counts. Damaged transcripts in
`unreadable/` are kept for inspection, not imported.

Restore the unmodified ZIP (up to 1 GiB) on the same account and server.
The signature requires the original `APP_SECRET`. Matching transcripts are
skipped; changed ones are restored as separate copies. Missing projects
leave their chats in your personal list. This restores conversation history,
not project files, artifact contents, running jobs, schedules or permissions.

### Edits your code, shows every diff

Open a project from chat and the agent reads, edits and runs commands in it.
Changes appear in the transcript as diffs tagged with the machine they ran on.

You can also start in a regular chat. After a successful file edit, Fuse reuses
the most specific saved project containing that file on that machine.
For a new project, the agent can name the root with `project_root`. Otherwise
Fuse looks for a checkout, a package manifest or a project layout (`src`,
`tests` or `.github`). Writing `~/work/demo/src/main.py` can start a **demo**
project. Without those signals, a one-off edit like saving a desktop launcher
leaves the chat unbound. The chat keeps its messages either way.

Only writes already allowed in the working directory can create a project.
Reading files, running shell commands, editing temp files or delegating to a
subagent won't move your chat. A one-time approval never creates a project.

### One prompt, many machines

Connect Linux, macOS and Windows machines with the `fuse-agent` connector (outbound
HTTPS only, no ports to open) or over SSH. One command runs on a whole list of
hosts at once, with a row per host so a failing box stands out.

### Talk to it while it works
Start a call from the message box and speak with a companion that knows the chat
and what the agent is doing. Think out loud without interrupting anything; say
"go ahead" and it hands the agent the instruction. Pause, interrupt or hang up at
any time. Speech runs on your own speech servers (`CALL_ENABLED`, set up in Admin
› Sources). `fuse-mobile/` holds iOS and Android shells that keep a call going
with the screen locked.

### Subagents that fan out

<img src="docs/screenshots/subagents.png" alt="Desktop view with the Activity inspector: one subagent running with its context and time, three finished, one failed and one stopped" width="100%">

Hand work to parallel subagents and get their reports back in the chat.
Background commands and log monitors report in the same way, even while the
main reply is still going.

### A terminal on every machine

<img src="docs/screenshots/terminal.png" alt="A terminal docked under the chat running top on qa-box, with live CPU, memory, disk and network figures above it" width="100%">

Open a shell on the chat's machine, Linux, macOS or Windows, right under the
conversation, with live CPU, memory, disk and network figures beside the
prompt. SSH hosts use an interactive SSH channel. On Linux, the connector
opens a login shell with a controlling terminal. `sudo` uses the machine's
normal password prompt and permissions. Automated connector commands still
run with `no_new_privs`.

For Linux services installed before 1.18.1, let the connector update first,
then run `fuse-agent install` once outside Fuse as the original install user.
This keeps the pairing but restarts the service, so finish active work first.
Binary updates alone leave the old service-wide `NoNewPrivileges` in place.

Each machine keeps its own projects. Mark one read-only, archive it, or start
a new chat in it with one click.

### Every model in one place

<img src="docs/screenshots/models.png" alt="Models page, Locked tab: the models that linking a Grok, Claude, ChatGPT, Cursor or NanoGPT account would unlock" width="100%">

- **Model sources**: local inference servers (llama.cpp, vLLM, Ollama; each
  with its own address, key and custom headers), any OpenAI-compatible endpoint
  (with key rotation), Ollama Cloud, and per-user OpenRouter, RouterPlus and
  Experiential Labs keys.
- **RouterPlus**: under **Sources › Add source › RouterPlus**, sign in or paste
  an API key. Pick your Pass tier if the key uses a subscription. Update it in
  **Plans › Accounts** if it changes. Fuse tracks included DeepSeek requests
  separately from prepaid usage; it cannot read your organization’s remaining
  allowance. Model IDs start with `routerplus/`. Rates refresh daily.
- **User endpoints** (optional): users add their own llama.cpp, Ollama, vLLM,
  LM Studio or other OpenAI-compatible server over https. An admin approves
  each one before anyone else can use it; owners then share it with picked
  people or everyone, with daily token limits and the models others may use,
  and each user turns it on (after a warning) or hides it.
- **Subscription pools**: link Grok, ChatGPT, Claude, Z.AI (GLM Coding Plan),
  Kimi Code, Devin, Xiaomi MiMo, Cursor and NanoGPT accounts, or Refuseless
  pay-as-you-go keys. Share them with everyone on Fuse, with anyone who has
  pool access, with other contributors, with people you pick, or keep them
  private; set daily token limits, a plan usage to stop lending at and the
  models others may use, for all your accounts or one by one.
- **The same ids work in chat and through `/v1`**, and new upstream models
  appear on their own.

### Artifacts beside the chat

<img src="docs/screenshots/artifacts.png" alt="Replies with inline artifacts: four key numbers compared with last week, and a bar chart of requests by model" width="100%">

Replies can publish live HTML or Markdown pages: dashboards, docs, small
tools. Every edit is a new version, and any one can be shared by link.

### Find past work

Ask Fuse to find chats and projects, search past messages by model, date,
speaker or phrase, or compare counts over time. For example, “Which models
did I most often ask to try again?” You approve read-only access once for
that turn, even in Bypass mode. This is separate from saved memory.
[How it works](docs/assistant.md).

### Memory you control

Opt-in notes that chats save and recall later, per project or global. Fuse
refuses to remember anything that looks like a secret.

### Skills

Procedures the agent follows, run with `/name`. Install from GitHub or
skills.sh, upload a zip, or have the agent write one. Skills that are off cost
no tokens.

### Make it yours

Sixteen themes plus your own colors, animated backdrops and a choice of
reading fonts. The default is black with an ice-blue accent.

### Take it with you

<img src="docs/screenshots/mobile.png" alt="Fuse chat on a phone in the Desktop view: a reply's opened steps and the composer" width="280" align="right">

- **Installable web app** on phones and tablets, with Web Push when a reply
  finishes or needs your approval.
- **Live sync**: the same chat streams in every tab and device at once.
- **Desktop app** for Windows, macOS and Linux (`fuse-desktop/`): one build
  for any Fuse server, updated from GitHub Releases.
- **Scheduled tasks** run a prompt on a clock in a chat or project.
- **Context meter** with automatic compaction, so long sessions keep going.

### Built to be trusted

- **Self-hosted.** Your chats, keys and machines stay on your server.
- **API keys are stored hashed.** Provider credentials are encrypted at rest.
- **Machine secrets are locked to your password.** SSH passwords and keys are
  encrypted with a key derived from your account password, so a stolen
  database dump does not reveal them.
- **Invite-only by default** after the first (admin) account.

<br clear="right">

---

## Install

Fuse needs **MariaDB 10.11+** (MySQL is not supported) and **Python 3.11+**
(Debian 12, Ubuntu 24.04 or newer), and serves HTTPS itself. Both installers
below create the database tables for you.

> [!TIP]
> **Use a domain.** Both installers ask for an optional domain (or take
> `--domain fuse.example.com`). It becomes `PUBLIC_BASE_URL`, the address in
> invite links and in the connector install line on the Machines page.
> Connectors verify Fuse's certificate, so the domain needs a trusted one: by
> default the installer gets a free Let's Encrypt certificate with
> [Caddy](https://caddyserver.com) (DNS pointing at the server, ports 80 and
> 443 open). Already running nginx or another proxy? Pass `--no-caddy` and
> point it at `https://127.0.0.1:8088`, passing on the browser's `Host`
> header and WebSocket upgrades (nginx: `proxy_set_header Host $host;`,
> and `client_max_body_size 32m;` so messages with many images get through).
> Without a domain, the dashboard works
> by IP with a self-signed certificate, but machines can't install the
> connector.

### Option 1: Docker (simplest)

Requires Docker with the Compose plugin (2.24.4 or newer). 1 GB of RAM is
enough; the installer sizes MariaDB's buffer pool to the host
(`DB_BUFFER_POOL` in `.env`).

```bash
git clone https://github.com/tifuck/fuse.git && cd fuse
./install.sh --docker            # or: ./install.sh --docker --domain fuse.example.com
```

This writes `.env` with a random `APP_SECRET` and database password, asks for
your domain, builds the image (including the connector binaries), and starts
Fuse, a bundled MariaDB, and Caddy if you chose a domain
(`docker-compose.caddy.yml`, enabled through `COMPOSE_FILE` in `.env`). Open
`https://your-domain` (or `https://localhost:8088`) and register the admin
account with the one-time setup token (`docker compose exec fuse cat data/setup-token`).

- Logs: `docker compose logs -f fuse`
- Update: `git pull && docker compose up -d --build`. The container reads the
  checkout's `.git` (read-only) to show users what changed after an update.
- Data lives in the `db`, `data`, and `certs` volumes.
- The container does not run as root, so `run_code`'s sandbox cannot start in it:
  agents use their file and shell tools directly instead.

<details>
<summary><b>Without the installer</b></summary>

Create `.env` with `APP_SECRET=` (48+ random characters) and `DB_PASSWORD=`
(hex), then run `docker compose up -d --build`. Optional settings go in
`config.env` (see `config.env.example`).

</details>

### Option 2: Installer on a Linux host

On Debian or Ubuntu, as root:

```bash
git clone https://github.com/tifuck/fuse.git && cd fuse
./install.sh                     # or: ./install.sh -y --domain fuse.example.com
```

<details>
<summary><b>What the installer does</b></summary>

It asks its questions first, then runs eight steps:

1. Writes `.env` with a random `APP_SECRET` and asks for your domain. An
   existing `.env` is kept.
2. Creates a Python virtual environment in `venv/`.
3. Installs the Python dependencies.
4. Sets up the database: installs `mariadb-server` if missing, creates a
   `fuse` database and user with a random password, and creates Fuse's tables
   (`scripts/init_db.py`).
5. Generates a self-signed TLS certificate in `certs/` for direct access on
   port 8088.
6. Builds the `fuse-agent` connector binaries. This needs `gcc` and
   `libssl-dev`, plus Go 1.25+ for the Windows and macOS connectors.
7. Installs and starts a `fuse.service` systemd unit.
8. With a domain, installs Caddy and serves `https://your-domain`. An existing
   Caddy config is never touched: the installer prints the site block to add
   instead.

</details>

Flags: `-y` (no prompts), `--domain NAME`, `--no-caddy`, `--no-service`,
`--database-url URL`, `--help`. Re-running it keeps existing config, certs
and tables. To add a domain or retry an interrupted setup, re-run with the
same `--domain` (and `--docker` if applicable). Both installers check the
local `/v1/health` for up to two minutes after starting Fuse. This does not
verify public DNS, the proxy or certificate issuance.

<details>
<summary><b>Bring your own database</b></summary>

Create an empty MariaDB database and a user with full rights on it, then:

```bash
./install.sh --database-url 'mysql://fuse:PASSWORD@db-host:3306/fuse'
```

Without root, this is the only way to set up the database. The service is
then installed as a systemd user unit.

</details>

<details>
<summary><b>Database tuning</b></summary>

MariaDB's defaults are sized for a tiny database. The installer (when it
installs MariaDB itself) and the Docker setup apply the settings below, with
the buffer pool at a quarter of the RAM (Docker: `DB_BUFFER_POOL` in `.env`); on a
server you brought yourself, add them to its config (for example
`/etc/mysql/mariadb.conf.d/90-fuse.cnf`) and restart MariaDB:

```ini
[mariadb]
innodb_flush_log_at_trx_commit = 1
innodb_buffer_pool_size = 1G
innodb_log_file_size = 512M
innodb_log_buffer_size = 64M
max_allowed_packet = 256M
```

| Setting | Default | Why |
| --- | --- | --- |
| `innodb_flush_log_at_trx_commit` | `1` | `1` syncs the disk on every commit, and a live chat commits several times a second. `2` syncs once a second instead: commits measured 17 ms → 0.06 ms on slow-sync storage. An OS crash or power loss can lose up to the last second of commits; a MariaDB crash loses nothing. Keep `1` if you cannot accept that. |
| `innodb_buffer_pool_size` | `128M` | The cache for table data. Chat transcripts outgrow the default quickly; use about a quarter of the RAM when MariaDB shares the host with Fuse. |
| `innodb_log_file_size`, `innodb_log_buffer_size` | `96M`, `16M` | Room for the multi-megabyte transcript rows a run rewrites. |
| `max_allowed_packet` | `16M` | A large transcript, attachment or escaped INSERT can exceed 16 MiB. Use at least 256 MiB to avoid dropped connections. |

On existing installations the installer leaves MariaDB's configuration alone.
Check `SELECT @@max_allowed_packet;` on a new connection after changing it
(256 MiB = 268435456 bytes). Compose applies the new setting when recreating `db`.

</details>

### After installing

- **The first account to register becomes the admin.** Until it exists,
  `/register` asks for a one-time setup token: Fuse writes it to
  `data/setup-token` (mode 0600) at startup,
  and removes it once the admin account is created. After that,
  registration is invite-only unless `ALLOW_REGISTER=true`; invite links
  expire after `INVITE_TTL_DAYS` (14).
- Add a model source under **Admin › Sources** (for example a llama.cpp or
  OpenAI-compatible URL and key), or link a subscription under **Sources**.
- Connect machines from **Machines**: the install line there uses your domain
  (`PUBLIC_BASE_URL`). If you skipped the domain, re-run the installer with
  `--domain`.
- Behind your own reverse proxy, have it reach Fuse from `127.0.0.1` or set
  `FORWARDED_ALLOW_IPS` to its address. Otherwise every user shares the
  proxy's IP for rate limits. Optionally set `TRUSTED_HOSTS` to your domain.

<details>
<summary><b>Forgot a password</b></summary>

`./venv/bin/python -m scripts.reset_password user@example.com` prints a new
one (Docker: `docker compose exec fuse python -m scripts.reset_password
user@example.com`). Saved SSH machine keys must then be entered again;
connector machines keep working.

</details>

### Updating

- Docker: `git pull && docker compose up -d --build`
- Bare metal: rebuild the connectors you serve before restarting (for a user
  service use `systemctl --user restart fuse`):

  ```bash
  set -e
  git pull --ff-only
  ./venv/bin/pip install -r requirements.txt
  make -C agent                 # Linux on the build host's architecture
  make -C agent windows         # Windows and macOS; omit only if unused
  sudo systemctl restart fuse
  ```

  The Windows and macOS builds need Go 1.25+. For Linux arm64 cross-builds
  see [Connector releases](docs/development.md#connector-releases). Serve
  `agent/dist/<version>/` from the current build: old flat binaries and builds
  for other versions are not published, including on the first update. Rebuild
  even if `agent/VERSION` hasn't changed.

Fuse upgrades its database when it starts, before it serves anything: no
migrations to run by hand, from any earlier release (MariaDB 10.5 or newer).
Back up the database before updating. A change that would lock a large table
for a while stops the start with a message saying so; set
`FUSE_ALLOW_BLOCKING_DDL=1` for that one start to let it run (expect a longer
start). `./venv/bin/python -m scripts.upgrade_db --plan` shows what the next
start would change, without changing anything.

### Backups and restore

Run `./backup-db.sh` on bare metal (requires `mariadb-dump`) or
`./backup-db.sh --docker` with the Compose database running. The latter runs
in a disposable Fuse container, not the host's Python environment (if upgrading
from an image without `mariadb-dump`, run `docker compose build fuse` first). Both write
an online SQL dump and its `.sha256` file to `backups/` on the host. Set
`FUSE_BACKUP_DIR` for a different directory or `FUSE_BACKUP_RETAIN_DB` for a
different number of dumps (default 14). Use a separate directory per database;
overlapping backups there fail rather than prune each other's files.

**Pending usage:** if `data/pending-usage/` is nonempty, back it up with
its matching SQL dump while Fuse is stopped. Restore both together before
startup, using the same `APP_SECRET`. Never combine this directory with a
newer or older dump. It holds encrypted accounting writes, not requests to
run again. Fuse pauses affected capped loans until it reconciles the writes.

**A SQL dump alone does not contain installed skills.** For a full backup, stop
the Fuse app (leave MariaDB running), take the dump above and archive the
matching skills directory before restarting. Set `dump` to the dump filename
without `backups/`. These examples use the default `data/skills`; substitute
`SKILLS_DIRECTORY` on both sides if configured, and mount it in Docker.

```bash
set -euo pipefail
umask 077
# Docker (run docker compose stop fuse before taking the dump):
docker compose run --rm --no-deps -T fuse python -m scripts.check_skill_files
docker compose run --rm --no-deps -T fuse sh -ec 'mkdir -p data/skills; tar -C data/skills -czf - .' > "backups/$dump.skills.tar.gz"
# Bare metal instead of the two Docker commands:
# ./venv/bin/python -m scripts.check_skill_files
# mkdir -p data/skills && tar -C data/skills -czf "backups/$dump.skills.tar.gz" .
(cd backups && sha256sum -- "$dump.skills.tar.gz" > "$dump.skills.tar.gz.sha256")
```

Keep encrypted off-host copies of the dump, skills archive, both checksums, `.env` (especially `APP_SECRET`),
`config.env` if present and `data/vapid.json` if generated. With Docker, copy
that file out with `docker compose cp fuse:/app/data/vapid.json backups/vapid.json`.
Never commit or put backups in a Docker build context outside the excluded
`backups/` directory.

**Docker restore:** use a fresh checkout of the matching version and a new
Compose project with empty volumes. Restore the saved settings and secrets
first. Stop the original Fuse instance before bringing up its replacement;
never run two copies against the same upstream accounts. In Bash, set `dump`
to the filename (without `backups/`) of a trusted backup:

```bash
set -euo pipefail
(cd backups && sha256sum -c -- "${dump}.sha256" "$dump.skills.tar.gz.sha256" && gzip -t -- "$dump")
docker compose up -d --wait db
gzip -dc -- "backups/$dump" | docker compose exec -T db sh -eu -c '
  export MYSQL_PWD="$MARIADB_PASSWORD"
  count=$(mariadb -u "$MARIADB_USER" "$MARIADB_DATABASE" -Nse "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE()")
  [ "$count" = 0 ] || { echo "Refusing to restore over existing tables" >&2; exit 1; }
  exec mariadb --max-allowed-packet=1G -u "$MARIADB_USER" "$MARIADB_DATABASE"'
docker compose build fuse volumes-owner
docker compose run --rm --no-deps -T volumes-owner
docker compose run --rm --no-deps -T fuse sh -ec 'umask 077; mkdir -p data/skills; tar -C data/skills -xzf -' < "backups/$dump.skills.tar.gz"
docker compose run --rm --no-deps -T fuse python -m scripts.check_skill_files
if [ -f backups/vapid.json ]; then
  docker compose run --rm --no-deps -T fuse sh -c 'umask 077; cat > data/vapid.json' < backups/vapid.json
fi
docker compose up -d --build
```

If import or verification fails, leave Fuse stopped. Retry with fresh volumes,
not a partial restore. On bare metal, verify both checksums the same way,
then pipe the decompressed SQL to `mariadb --max-allowed-packet=1G` with an
empty target database and a private client option file. Restore the matching
settings and keys, extract the trusted skills archive into the empty skills
directory as the service user and run `./venv/bin/python -m scripts.check_skill_files`
before startup. For older backups without an archive, recover that directory
from the original host or a filesystem backup. A missing skill cannot be
reconstructed from its database hash.

---

## Configuration

Settings live in `config.env` and secrets in `.env` (`.env` wins if both set a
key; the environment wins over both). `config.env.example` and `.env.example`
document them; the full list, with defaults, is in `app/config.py`. The common
ones:

| Variable | File | Purpose |
| --- | --- | --- |
| `APP_SECRET` | `.env` | Required. Signs sessions and encrypts stored provider credentials. Changing it invalidates both. |
| `DATABASE_URL` | `.env` | `mysql://user:password@host:3306/database` |
| `PUBLIC_BASE_URL` | `config.env` | Public HTTPS URL (`https://your-domain`), used in connector install lines and invite links. Needs a trusted certificate. |
| `ALLOW_REGISTER` | `config.env` | Open registration (default: invite-only after the first user) |
| `LLAMA_BASE_URL`, `LLAMA_API_KEY` | `config.env`, `.env` | Optional site-wide llama.cpp backend |
| `USER_ENDPOINTS_ENABLED` | `config.env` | Users may add their own inference servers on Sources (default: off). `USER_ENDPOINTS_REQUIRE_APPROVAL` (default on) makes an admin approve each one and each change; `USER_ENDPOINTS_ALLOW_SHARE_ALL`, `USER_ENDPOINTS_MAX_PER_USER` and `USER_ENDPOINTS_MAX_INVITES` set the limits |
| `GITHUB_TOKEN` | `.env` | Optional, raises the GitHub rate limit for skill installs |

> [!IMPORTANT]
> [Back up the database, settings and keys](#backups-and-restore) before updating.
> Regenerating VAPID keys breaks existing push subscriptions.

## Development

[`docs/development.md`](docs/development.md) covers the code layout, model
backends, conventions, and how to run the tests (pytest against disposable
MariaDB schemas, Node unit suites, Playwright browser suites).

## A note on subscription pools

Subscription pools sign in through each provider's own CLI login flow. Using
them through a shared router may conflict with a provider's terms of service;
that is between you and the provider.

## License

MIT, see [LICENSE](LICENSE). Vendored code under `agent/third_party/`,
`static/vendor/`, and `static/dict/` keeps its own license.
