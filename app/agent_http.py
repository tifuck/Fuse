"""Public connector endpoints: install script, binaries, agent WebSocket. No cookies."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import stat
import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, PlainTextResponse, JSONResponse

from .config import ROOT
from .hosts import _CODE_RE, public_origin
from .security import client_ip, limiter
from . import agent_hub

router = APIRouter()
logger = logging.getLogger(__name__)

VERSION_FILE = ROOT / "agent" / "VERSION"
BINARIES = {
    "linux-amd64": "fuse-agent-linux-amd64",
    "linux-arm64": "fuse-agent-linux-arm64",
    "macos-amd64": "fuse-agent-macos-amd64",
    "macos-arm64": "fuse-agent-macos-arm64",
    "windows-amd64": "fuse-agent-windows-amd64.exe",
    "windows-arm64": "fuse-agent-windows-arm64.exe",
}
_SAFE_BIN = re.compile(
    r"^fuse-agent-((linux|macos)-(amd64|arm64)|windows-(amd64|arm64)\.exe)(\.sha256)?$"
)


def agent_version() -> str:
    try:
        text = VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"
    return text if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", text) else "0.0.0"


# Pin the version and directory together for the life of the process. Pulling a
# new VERSION or skipping one platform's build cannot relabel a previous build.
RELEASE = agent_version()
DIST = ROOT / "agent" / "dist" / RELEASE
# A manifest and a checksum request can miss together. Keep one digest and
# one worker lock per binary so other platforms can still be served.
_SHA_LOCKS = {name: threading.Lock() for name in BINARIES.values()}
_SHA_CACHE: dict[str, tuple[tuple[Path, int, int, int], str]] = {}


def _binary_stat(path: Path) -> os.stat_result | None:
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _sha256(path: Path, st: os.stat_result | None = None) -> str:
    with _SHA_LOCKS[path.name]:
        st = st or path.stat()
        key = (path, st.st_size, st.st_mtime_ns, st.st_ino)
        hit = _SHA_CACHE.get(path.name)
        if hit is not None and hit[0] == key:
            return hit[1]
        with path.open("rb") as fh:
            digest = hashlib.file_digest(fh, "sha256").hexdigest()
        _SHA_CACHE[path.name] = (key, digest)
        return digest


def _origin() -> str:
    # Never derive the install base from the request Host header: a spoofed
    # Host would bake an attacker origin into the installer. Config only.
    return public_origin()


def manifest_payload() -> dict:
    origin = _origin()
    binaries = {}
    for key, name in BINARIES.items():
        path = DIST / name
        st = _binary_stat(path)
        if st is None:
            continue
        binaries[key] = {
            "path": f"/agent/dist/{name}",
            "url": f"{origin}/agent/dist/{name}" if origin else f"/agent/dist/{name}",
            "sha256": _sha256(path, st),
            "size": st.st_size,
        }
    return {"version": RELEASE, "binaries": binaries}


def install_script(code: str = "", mac_only: bool = False) -> str:
    """The Linux and macOS installer; mac_only refuses any other system."""
    origin = _origin()
    # fullmatch: `$` alone would accept a trailing newline and bake a broken
    # (multi-line) default into the script.
    baked = code if _CODE_RE.fullmatch(code or "") else ""
    return f"""#!/bin/sh
set -eu
# Fuse connector installer. HTTPS only. Pairing code is single-use.
BASE="{origin}"
CODE="${{1:-{baked}}}"
FOREGROUND=0
for arg in "$@"; do
  case "$arg" in
    --foreground|--once) FOREGROUND=1 ;;
    fuse_*) CODE="$arg" ;;
  esac
done
if [ -z "$BASE" ]; then
  echo "fuse-agent: missing public URL" >&2
  exit 1
fi
if [ -z "$CODE" ]; then
  echo "usage: curl -fsSL $BASE/install.sh | sh -s -- fuse_XXXX" >&2
  echo "   or: curl -fsSL $BASE/i/fuse_XXXX | sh" >&2
  exit 1
fi
command -v curl >/dev/null 2>&1 || {{ echo "fuse-agent: curl is required" >&2; exit 1; }}
OS=$(uname -s)
case "$OS" in
  Linux) PLAT=linux ;;
  Darwin) PLAT=macos ;;
  *) echo "fuse-agent: this installer is for Linux and macOS; connect this $OS machine with SSH instead" >&2; exit 1 ;;
esac
MAC_ONLY="{1 if mac_only else 0}"
if [ "$MAC_ONLY" = 1 ] && [ "$PLAT" != macos ]; then
  echo "fuse-agent: this is the macOS install line; copy the line for $OS from the Machines page" >&2
  exit 1
fi
ARCH=$(uname -m)
# A Rosetta shell reports x86_64 on Apple silicon.
if [ "$PLAT" = macos ] && [ "$(sysctl -n hw.optional.arm64 2>/dev/null)" = 1 ]; then
  ARCH=arm64
fi
case "$ARCH" in
  x86_64|amd64) SKU=$PLAT-amd64 ;;
  aarch64|arm64) SKU=$PLAT-arm64 ;;
  *) echo "fuse-agent: unsupported architecture: $ARCH" >&2; exit 1 ;;
esac
NAME="fuse-agent-$SKU"
TMP=$(mktemp -d "${{TMPDIR:-/tmp}}/fuse-agent.XXXXXXXX")
chmod 700 "$TMP"
trap 'rm -rf "$TMP"' EXIT INT HUP
echo "Downloading $NAME from $BASE ..."
curl -fsSL "$BASE/agent/dist/$NAME" -o "$TMP/fuse-agent"
SUM=$(curl -fsSL "$BASE/agent/dist/$NAME.sha256" 2>/dev/null || true)
if [ -z "$SUM" ]; then
  echo "fuse-agent: checksum unavailable" >&2
  exit 1
fi
EXPECT=$(echo "$SUM" | awk '{{print $1}}')
GOT=$(command -v sha256sum >/dev/null 2>&1 && sha256sum "$TMP/fuse-agent" | awk '{{print $1}}' || openssl dgst -sha256 "$TMP/fuse-agent" | awk '{{print $NF}}')
if [ -z "$EXPECT" ] || [ "$EXPECT" != "$GOT" ]; then
  echo "fuse-agent: checksum mismatch" >&2
  exit 1
fi
chmod 755 "$TMP/fuse-agent"
# exec keeps the connector's exit code, signals and terminal, but the EXIT
# trap never runs after it: this waits for the process and then cleans up.
(trap '' HUP; while kill -0 $$ 2>/dev/null; do sleep 2; done; rm -rf "$TMP") >/dev/null 2>&1 &
if [ "$FOREGROUND" = "1" ]; then
  exec "$TMP/fuse-agent" run --url "$BASE" --code "$CODE"
fi
exec "$TMP/fuse-agent" install --url "$BASE" --code "$CODE"
"""


def install_ps1(code: str = "") -> str:
    origin = _origin()
    baked = code if _CODE_RE.fullmatch(code or "") else ""
    return f"""# Fuse connector installer. HTTPS only. Pairing code is single-use.
$ErrorActionPreference = 'Stop'
$Base = '{origin}'
$Code = '{baked}'
foreach ($arg in $args) {{
  if ($arg -like 'fuse_*') {{ $Code = [string]$arg }}
}}
if (-not $Base) {{
  Write-Error 'fuse-agent: missing public URL'
  exit 1
}}
if (-not $Code) {{
  Write-Error "usage: irm $Base/install.ps1 | iex"
  Write-Error "   or: irm $Base/i/fuse_XXXX.ps1 | iex"
  exit 1
}}
$Arch = $env:PROCESSOR_ARCHITEW6432
if (-not $Arch) {{ $Arch = $env:PROCESSOR_ARCHITECTURE }}
switch ($Arch) {{
  'AMD64' {{ $Sku = 'windows-amd64' }}
  'ARM64' {{ $Sku = 'windows-arm64' }}
  default {{
    Write-Error "fuse-agent: unsupported architecture: $Arch"
    exit 1
  }}
}}
$Name = "fuse-agent-$Sku.exe"
$Tmp = Join-Path $env:TEMP ("fuse-agent-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $Tmp | Out-Null
try {{
  $Exe = Join-Path $Tmp 'fuse-agent.exe'
  Write-Host "Downloading $Name from $Base ..."
  Invoke-WebRequest -UseBasicParsing -Uri "$Base/agent/dist/$Name" -OutFile $Exe
  try {{
    $SumResp = Invoke-WebRequest -UseBasicParsing -Uri "$Base/agent/dist/$Name.sha256"
  }} catch {{
    Write-Error 'fuse-agent: checksum unavailable'
    exit 1
  }}
  $Expect = (($SumResp.Content.ToString() -split '\\s+')[0]).ToLowerInvariant()
  if (-not $Expect) {{
    Write-Error 'fuse-agent: checksum unavailable'
    exit 1
  }}
  $Got = (Get-FileHash -Algorithm SHA256 -Path $Exe).Hash.ToLowerInvariant()
  if ($Expect -ne $Got) {{
    Write-Error 'fuse-agent: checksum mismatch'
    exit 1
  }}
  & $Exe install --url $Base --code $Code
  if ($LASTEXITCODE -ne 0 -and $null -ne $LASTEXITCODE) {{ exit $LASTEXITCODE }}
}} finally {{
  Remove-Item -Recurse -Force $Tmp -ErrorAction SilentlyContinue
}}
"""


@router.get("/agent/v1/manifest")
async def manifest(request: Request):
    if not limiter.allow(f"agent-manifest:{client_ip(request)}", 30, 60):
        raise HTTPException(429, "Too many requests")
    payload = await asyncio.to_thread(manifest_payload)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get("/agent/dist/{name}")
async def dist_file(name: str, request: Request):
    if not _SAFE_BIN.fullmatch(name):
        raise HTTPException(404, "not found")
    # Generous: whole fleets behind one NAT IP update at once.
    if not limiter.allow(f"agent-dist:{client_ip(request)}", 120, 60):
        raise HTTPException(429, "Too many requests")
    return await asyncio.to_thread(_dist_response, name)


def _dist_response(name: str):
    path = DIST / name.removesuffix(".sha256")
    st = _binary_stat(path)
    if st is None:
        raise HTTPException(404, "not found")
    if name.endswith(".sha256"):
        digest = _sha256(path, st)
        return PlainTextResponse(f"{digest}  {path.name}\n", media_type="text/plain")
    return FileResponse(
        path,
        stat_result=st,
        media_type="application/octet-stream",
        filename=name,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def _require_origin() -> str:
    origin = _origin()
    # The installer downloads and runs the binary (and its checksum) from
    # this origin: over plain HTTP anyone on the path could swap both.
    if not origin.startswith("https://"):
        raise HTTPException(503, "PUBLIC_BASE_URL must be an https:// URL")
    return origin


@router.get("/install.sh")
async def install_sh(request: Request):
    _require_origin()
    if not limiter.allow(f"agent-install:{client_ip(request)}", 30, 60):
        raise HTTPException(429, "Too many requests")
    return PlainTextResponse(install_script(""), media_type="text/plain; charset=utf-8")


@router.get("/install.ps1")
async def install_ps1_route(request: Request):
    _require_origin()
    if not limiter.allow(f"agent-install:{client_ip(request)}", 30, 60):
        raise HTTPException(429, "Too many requests")
    return PlainTextResponse(install_ps1(""), media_type="text/plain; charset=utf-8")


@router.get("/i/{code}")
async def install_with_code(code: str, request: Request):
    _require_origin()
    if not limiter.allow(f"agent-install:{client_ip(request)}", 30, 60):
        raise HTTPException(429, "Too many requests")
    raw, kind = code or "", ""
    if raw.endswith((".ps1", ".mac")):
        raw, kind = raw[:-4], raw[-3:]
    if not _CODE_RE.fullmatch(raw):
        raise HTTPException(404, "not found")
    body = install_ps1(raw) if kind == "ps1" else install_script(raw, mac_only=kind == "mac")
    return PlainTextResponse(body, media_type="text/plain; charset=utf-8")


@router.websocket("/agent/v1/connect")
async def connect(ws: WebSocket):
    ip = client_ip(ws)
    # Bound unauthenticated opens, including sockets that never send a hello.
    # A fleet can reconnect through one NAT; the hub charges verified tokens
    # per machine, and keeps the tighter IP limit for pairings and failures.
    if not limiter.allow(f"agent-ws-open:{ip}", 3000, 60) or agent_hub.hello_blocked(ip):
        await ws.close(code=4429)
        return
    await ws.accept()
    try:
        await agent_hub.handle_socket(ws, ip=ip)
    except Exception:
        logger.exception("agent socket failed")
        try:
            await ws.close()
        except Exception:
            pass
