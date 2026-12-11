"""The Antigravity CLI's release, read from its official update manifest.

Cloud Code Assist serves Antigravity OAuth only to the official client: every
request must carry a `antigravity/cli/<version>` User-Agent (checked
2026-12-01 against the same token: the gate is the `antigravity/` prefix
alone; version, build id, OS and auth method in it are not validated). The
version here keeps the string current without a release: a weekly read of the
manifest the CLI's own installer uses (`antigravity.google/cli/install.sh`).
The build id (`cl=`) is a constant of each release's binary, so it is looked
up per version; a version without a known build keeps the configured one.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import platform
import re
import time

import httpx

from ..config import ROOT, settings

logger = logging.getLogger(__name__)
WEEK = 7 * 24 * 60 * 60
RETRY = 6 * 60 * 60
# The CLI installer's release repository (DOWNLOAD_BASE_URL in install.sh).
MANIFEST_BASE = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
CACHE_PATH = ROOT / "data" / "antigravity-cli-version.json"
# The build id each release's binary sends as `cl=` (read off the live CLI).
BUILDS = {"1.5.20": "1031873201", "1.5.21": "1033148117"}
# The CLI's Go oauth2 client sends Go's default User-Agent to Google's OAuth
# endpoints (token, userinfo); only Cloud Code Assist sees the antigravity UA.
GO_USER_AGENT = "Go-http-client/1.1"
_version: str | None = None
_next_check = 0.0
_loaded = False
_lock = asyncio.Lock()


def _valid(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", value) is not None


def _platform() -> str:
    """The manifest name for this machine, as install.sh derives it."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("aarch64", "arm64") else "amd64" if machine in ("x86_64", "amd64") else machine
    if system == "darwin":
        return f"darwin_{arch}"
    if system == "linux":
        return f"linux_{arch}"
    return f"windows_{arch}"


def _load() -> None:
    global _loaded, _version, _next_check
    if _loaded:
        return
    _loaded = True
    try:
        data = json.loads(CACHE_PATH.read_text())
        if not isinstance(data, dict) or not _valid(data.get("version")):
            return
        _version = data["version"]
        checked = float(data.get("checked_at", 0))
        now = time.time()
        if math.isfinite(checked) and 0 < checked <= now:
            _next_check = checked + WEEK
    except (OSError, ValueError, TypeError):
        pass


def current_version() -> str:
    if not settings.antigravity_cli_version_auto_refresh:
        return settings.antigravity_cli_version
    _load()
    return _version or settings.antigravity_cli_version


def build_id(version: str | None = None) -> str:
    return BUILDS.get(version or current_version(), settings.antigravity_cli_build)


def user_agent(version: str | None = None, *, auth_method: str = "consumer") -> str:
    """The CLI's User-Agent, byte for byte: `antigravity/cli/<v> (aidev_client;
    os_type=<os>; arch=<arch>; cl=<build>; auth_method=<method>)`. Its
    unauthenticated reads (the plugin marketplace) send it without
    auth_method (auth_method="")."""
    system = platform.system().lower()
    os_type = {"linux": "linux", "darwin": "darwin", "windows": "windows"}.get(system, system or "linux")
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("aarch64", "arm64") else "amd64"
    return (
        f"antigravity/cli/{version or current_version()} (aidev_client; os_type={os_type}; arch={arch}; "
        f"cl={build_id(version)}" + (f"; auth_method={auth_method})" if auth_method else ")")
    )


async def refresh_due() -> None:
    global _version, _next_check
    if not settings.antigravity_cli_version_auto_refresh:
        return
    _load()
    async with _lock:
        now = time.time()
        if now < _next_check:
            return
        _next_check = now + RETRY
        url = f"{MANIFEST_BASE}/{_platform()}.json"
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                # As the CLI's updater asks: Go's own headers, nothing of httpx's.
                request = client.build_request("GET", url)
                request.headers = httpx.Headers([("Host", httpx.URL(url).host), ("User-Agent", GO_USER_AGENT), ("Accept-Encoding", "gzip")])
                response = await client.send(request)
                response.raise_for_status()
                manifest = response.json()
                version = manifest.get("version") if isinstance(manifest, dict) else None
                if not _valid(version):
                    raise ValueError("manifest has no valid version")
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Antigravity CLI version check failed at %s: %s", url, exc)
            return
        previous = current_version()
        _version = version
        # Atomic replacement keeps the previous cache intact on failure.
        try:
            temp = CACHE_PATH.with_suffix(".tmp")
            temp.write_text(json.dumps({"version": version, "checked_at": now}) + "\n")
            temp.replace(CACHE_PATH)
        except OSError:
            logger.exception("Could not persist Antigravity CLI version")
        else:
            _next_check = now + WEEK
        if previous != version:
            logger.info("Antigravity CLI version updated: %s -> %s", previous, version)


async def force_refresh() -> bool:
    """Check the manifest now. True when the version changed."""
    global _next_check
    if not settings.antigravity_cli_version_auto_refresh:
        return False
    before = current_version()
    _next_check = 0.0
    await refresh_due()
    return current_version() != before
