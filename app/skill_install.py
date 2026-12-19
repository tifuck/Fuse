"""Disk persist, zip/md upload, skills.sh search, GitHub zipball install."""
from __future__ import annotations

import contextvars
import hashlib
import io
import logging
import os
import re
import secrets
import shutil
import time
import zipfile
import zlib
from pathlib import Path
from urllib.parse import quote, urlparse

from .config import ROOT, settings
from .search.ssrf import pin_https_url, public_http_url, public_ips
from .security import limiter
from .skill_parse import NAME_RE, SkillError, parse_skill_md

logger = logging.getLogger("app.skills")

ALLOWED_EXT = {
    ".md", ".txt", ".py", ".js", ".mjs", ".cjs", ".ts", ".sh", ".json", ".yml", ".yaml",
    ".toml", ".html", ".css", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp",
}
BINARY_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
MAX_UNCOMPRESSED = 1 * 1024 * 1024
MAX_FILES = 50
MAX_DEPTH = 4
MAX_ZIP = 1 * 1024 * 1024
MAX_ZIPBALL = 8 * 1024 * 1024
# Loose scan bounds for whole-repo zipballs; the skill itself is bounded later
# by filter_skill_files. Keeps a many-entry archive from decompressing unbounded.
MAX_LOOSE_TOTAL = 32 * 1024 * 1024
MAX_LOOSE_FILES = 4000
MAX_FILE = 256 * 1024
_SEG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_GH_HOSTS = {"github.com", "api.github.com", "raw.githubusercontent.com", "codeload.github.com"}
_SKILLS_HOSTS = {"skills.sh", "www.skills.sh"}
# Invisible and bidi characters hide text from whoever reviews a skill. ZWJ
# (U+200D) and the emoji variation selectors stay allowed: emoji use them.
_HIDDEN = re.compile(
    "[\u00ad\u200b\u200c\u200e\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff"
    "\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)
_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_TTL = 45.0
_CACHE_MAX = 200
# A folder named after the skill id. A repo-root SKILL.md says nothing about
# which skill it is: it counts only when its frontmatter name is the id.
LAYOUTS = (
    "skills/{id}/SKILL.md",
    "{id}/SKILL.md",
    ".claude/skills/{id}/SKILL.md",
    ".agents/skills/{id}/SKILL.md",
    ".opencode/skills/{id}/SKILL.md",
)


def data_dir() -> Path:
    path = Path(settings.skills_directory).expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def user_dir(user_id: int) -> Path:
    path = data_dir() / str(int(user_id))
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def skill_dir(user_id: int, slug: str) -> Path:
    return user_dir(user_id) / slug


def valid_github_source(source: str) -> bool:
    if not isinstance(source, str) or source.count("/") != 1:
        return False
    owner, repo = source.split("/")
    for part in (owner, repo):
        if part in (".", "..") or part.startswith(".") or not _SEG.match(part):
            return False
    return True


def content_hash(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(files[path])
        digest.update(b"\0")
    return digest.hexdigest()


def _safe_rel(path: str, *, max_depth: int = MAX_DEPTH) -> str:
    raw = str(path or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or ":" in raw.split("/")[0]:
        raise SkillError("invalid skill path")
    if "\x00" in raw or ".." in Path(raw).parts:
        raise SkillError("invalid skill path")
    parts = [p for p in raw.split("/") if p and p != "."]
    if not parts:
        raise SkillError("invalid skill path")
    if len(parts) - 1 > max_depth:
        raise SkillError("skill tree too deep")
    return "/".join(parts)


def hidden_char(text: str) -> str | None:
    """The first invisible or bidi character in text, as U+XXXX, or None."""
    found = _HIDDEN.search(text)
    return f"U+{ord(found.group()):04X}" if found else None


def validate_files(files: dict[str, bytes]) -> None:
    if not files or "SKILL.md" not in files:
        raise SkillError("SKILL.md is required")
    if len(files) > MAX_FILES:
        raise SkillError("too many files")
    total = 0
    for rel, blob in files.items():
        _safe_rel(rel)
        if not isinstance(blob, (bytes, bytearray)):
            raise SkillError("invalid skill file")
        if len(blob) > MAX_FILE:
            raise SkillError("skill file too large")
        total += len(blob)
        ext = Path(rel).suffix.lower()
        if ext not in ALLOWED_EXT:
            raise SkillError(f"disallowed file type: {rel}")
        if ext not in BINARY_EXT:
            try:
                hidden = hidden_char(bytes(blob).decode("utf-8-sig"))
            except UnicodeDecodeError:
                hidden = None  # not UTF-8: the model never reads it as text
            if hidden:
                raise SkillError(f"hidden character {hidden} in {rel}")
    if total > MAX_UNCOMPRESSED:
        raise SkillError("skill too large")


def persist_tree(user_id: int, slug: str, files: dict[str, bytes], *, commit=None) -> str:
    """Atomic replace of data/skills/{uid}/{slug}/. Returns content_hash.

    commit(digest), when given, runs after the swap; if it raises, the new
    tree is removed and the previous version restored before re-raising."""
    if not NAME_RE.fullmatch(slug or ""):
        raise SkillError("invalid skill name")
    validate_files(files)
    canonical = {}
    for rel, blob in files.items():
        safe = _safe_rel(rel)
        if safe in canonical:
            raise SkillError("duplicate skill path")
        canonical[safe] = blob
    files = canonical
    digest = content_hash(files)
    parent = user_dir(user_id)
    dest = parent / slug
    nonce = secrets.token_hex(8)
    tmp = parent / f".tmp-{slug}-{nonce}"
    old = parent / f".old-{slug}-{nonce}"
    moved_aside = False
    try:
        tmp.mkdir(mode=0o700)
        for rel, blob in files.items():
            target = tmp / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
            fd = os.open(target, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        dir_fd = os.open(tmp, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        if dest.exists():
            dest.rename(old)
            moved_aside = True
        tmp.rename(dest)
    except SkillError:
        shutil.rmtree(tmp, ignore_errors=True)
        if moved_aside and not dest.exists():
            _restore_aside(old, dest)
        raise
    except Exception as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        if moved_aside and not dest.exists():
            _restore_aside(old, dest)
        logger.warning("persist_tree failed slug=%s: %s", slug, type(exc).__name__)
        raise SkillError("could not store skill") from exc
    if commit is not None:
        try:
            commit(digest)
        except BaseException:
            shutil.rmtree(dest, ignore_errors=True)
            if moved_aside:
                _restore_aside(old, dest)
            raise
    # Only now is the swap complete: the previous version is expendable.
    shutil.rmtree(old, ignore_errors=True)
    return digest


def _restore_aside(old: Path, dest: Path) -> None:
    """Put the only remaining copy of the previous version back in place."""
    try:
        old.rename(dest)
    except Exception:
        logger.exception(
            "Could not restore previous skill copy from %s to %s; the data is preserved at the .old- path",
            old,
            dest,
        )


def _tree_hash(root: Path) -> str:
    return content_hash({p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()})


def sweep_partial_swaps(base_dir=None, row_hash=None) -> list[str]:
    """Recover from a crash mid-swap: restore the newest .old-* when the live
    dir is missing, and clear stale .tmp-* staging dirs. Returns recovered slugs.

    row_hash(user_id, slug) gives the committed user_skills.content_hash (None
    without a row). An interrupted replacement or deletion gets its previous
    tree back. A first install without a row is set aside for a clean retry."""
    root = Path(base_dir) if base_dir else data_dir()
    recovered: list[str] = []
    if not root.is_dir():
        return recovered
    for user_path in root.iterdir():
        if not user_path.is_dir():
            continue
        uid = int(user_path.name) if user_path.name.isdigit() else None
        committed = (lambda slug: row_hash(uid, slug)) if row_hash and uid is not None else (lambda slug: None)
        by_slug: dict[str, list[Path]] = {}
        deleting: dict[str, Path] = {}
        for entry in user_path.iterdir():
            if not entry.is_dir():
                continue
            name = entry.name
            if name.startswith(".tmp-del-"):
                slug = name[len(".tmp-del-"):].rsplit("-", 1)[0]
                if slug in deleting:
                    shutil.rmtree(deleting[slug], ignore_errors=True)
                deleting[slug] = entry
            elif name.startswith(".tmp-"):
                shutil.rmtree(entry, ignore_errors=True)
            elif name.startswith(".old-"):
                by_slug.setdefault(name[len(".old-"):].rsplit("-", 1)[0], []).append(entry)
            elif (row_hash and uid is not None and NAME_RE.fullmatch(name) and (entry / "SKILL.md").is_file()
                  and committed(name) is None):
                # No .old-* exists for a first install. Keep the orphan's
                # files, but free the slug that replace=False checks.
                entry.rename(user_path / f".orphan-{name}-{secrets.token_hex(8)}")
                recovered.append(f"{user_path.name}/{name}")
        for slug, trash in deleting.items():
            if not (user_path / slug).exists() and committed(slug):
                _restore_aside(trash, user_path / slug)
                recovered.append(f"{user_path.name}/{slug}")
            else:
                shutil.rmtree(trash, ignore_errors=True)
        for slug, olds in by_slug.items():
            live = user_path / slug
            newest = max(olds, key=lambda p: p.stat().st_mtime)
            stored = committed(slug) if live.exists() else None
            if stored and stored != _tree_hash(live) and stored == _tree_hash(newest):
                shutil.rmtree(live, ignore_errors=True)
            if not live.exists():
                _restore_aside(newest, live)
                recovered.append(f"{user_path.name}/{slug}")
                olds.remove(newest)
            for stale in olds:
                shutil.rmtree(stale, ignore_errors=True)
    return recovered


def remove_tree(user_id: int, slug: str, *, commit=None) -> None:
    """Delete a skill dir. commit(), when given, runs after the dir is moved
    aside; if it raises, the dir is put back before re-raising."""
    path = skill_dir(user_id, slug)
    # .tmp- so a crash leaves it for sweep_partial_swaps to clear, never restore.
    trash = path.with_name(f".tmp-del-{slug}-{secrets.token_hex(8)}")
    moved = False
    if path.exists():
        path.rename(trash)
        moved = True
    if commit is not None:
        try:
            commit()
        except BaseException:
            if moved:
                _restore_aside(trash, path)
            raise
    if moved:
        shutil.rmtree(trash, ignore_errors=True)


def _zip_is_symlink(info: zipfile.ZipInfo) -> bool:
    if info.is_dir():
        return False
    return (info.external_attr >> 16) & 0o170000 == 0o120000


# A loose scan keeps the path of an oversized file without inflating it.
# Refuse it only if it belongs to the selected skill, not an unrelated one.
_Archive = dict[str, bytes | None]


def files_from_zip(data: bytes, *, max_compressed: int = MAX_ZIP, loose: bool = False) -> _Archive:
    if not data or len(data) > max_compressed:
        raise SkillError("zip too large")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillError("invalid zip") from exc
    total = 0
    raw: _Archive = {}
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if name.endswith("/") or info.is_dir():
            continue
        if _zip_is_symlink(info):
            if loose:
                continue
            raise SkillError("symlinks are not allowed")
        if not loose:
            if info.file_size > MAX_FILE:
                raise SkillError("skill file too large")
            total += info.file_size
            if total > MAX_UNCOMPRESSED:
                raise SkillError("skill too large")
            rel = _safe_rel(name)
        else:
            try:
                rel = _safe_rel(name, max_depth=16)
            except SkillError:
                continue
            if len(raw) >= MAX_LOOSE_FILES:
                raise SkillError("too many files")
            if rel in raw:
                raise SkillError("duplicate skill path")
            if info.file_size > MAX_FILE:
                raw[rel] = None
                continue
            total += info.file_size
            if total > MAX_LOOSE_TOTAL:
                raise SkillError("skill too large")
        try:
            raw[rel] = zf.read(info)
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError, zlib.error) as exc:
            # Bad CRC, encrypted or unsupported entries: the archive is unusable.
            raise SkillError("invalid zip") from exc
    if not raw:
        raise SkillError("zip is empty")
    return raw


def _skill_md_paths(files: _Archive) -> list[str]:
    return [p for p in files if Path(p).name == "SKILL.md"]


def slice_skill_root(files: _Archive, root_md: str) -> _Archive:
    """The files under root_md's folder, relative to it. A subfolder with its
    own SKILL.md is another skill (a repo-root skill beside skills/x/) and stays
    out, as do hidden folders and files (.github/, .vscode/)."""
    parent = str(Path(root_md).parent).replace("\\", "/")
    prefix = "" if parent in (".", "") else parent.rstrip("/") + "/"
    nested = [p[len(prefix) : -len("SKILL.md")] for p in _skill_md_paths(files) if p != root_md and p.startswith(prefix)]
    sliced: _Archive = {}
    for path, blob in files.items():
        if path == root_md:
            sliced["SKILL.md"] = blob
        elif path.startswith(prefix):
            rel = path[len(prefix) :]
            if rel and not rel.startswith(".") and "/." not in rel and not any(rel.startswith(other) for other in nested):
                sliced[rel] = blob
    if "SKILL.md" not in sliced:
        raise SkillError("SKILL.md is required")
    return sliced


def _decode_md(blob: bytes | None) -> str:
    if blob is None:
        raise SkillError("skill file too large")
    try:
        return blob.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SkillError("SKILL.md must be UTF-8") from exc


def filter_skill_files(files: _Archive) -> dict[str, bytes]:
    """Keep allowlisted files under the skill root. SKILL.md is required; a
    skill over the file or size limits is refused rather than installed in part."""
    out: dict[str, bytes] = {}
    for rel, blob in files.items():
        if Path(rel).suffix.lower() not in ALLOWED_EXT:
            continue
        safe = _safe_rel(rel)
        if blob is not None and not isinstance(blob, (bytes, bytearray)):
            raise SkillError("invalid skill file")
        if blob is None or len(blob) > MAX_FILE:
            raise SkillError("skill file too large")
        out[safe] = bytes(blob)
    if "SKILL.md" not in out:
        raise SkillError("SKILL.md is required")
    if len(out) > MAX_FILES:
        raise SkillError(f"too many files: a skill holds at most {MAX_FILES}")
    if sum(len(b) for b in out.values()) > MAX_UNCOMPRESSED:
        raise SkillError(f"skill too large: at most {MAX_UNCOMPRESSED // (1024 * 1024)} MB in all")
    return out


def extract_skill_files(files: _Archive, *, skill_id: str | None = None) -> tuple[str, dict[str, bytes]]:
    """Find a SKILL.md root. Returns (slug, files-relative-to-root)."""
    md_paths = _skill_md_paths(files)
    if not md_paths:
        raise SkillError("SKILL.md is required")
    chosen = None
    if skill_id:
        for layout in LAYOUTS:
            candidate = layout.format(id=skill_id)
            if candidate in files:
                chosen = candidate
                break
        if chosen is None:
            matches = []
            for path in md_paths:
                try:
                    # No slug here: slug= forces the parsed name to skill_id,
                    # which made every candidate "match".
                    parsed = parse_skill_md(_decode_md(files[path]))
                except (SkillError, UnicodeDecodeError):
                    continue
                if parsed["name"] == skill_id:
                    matches.append(path)
            if matches:
                matches.sort(key=lambda p: p.count("/"))
                chosen = matches[0]
        if chosen is None:
            # Last resort: any SKILL.md whose folder name is the skill id.
            for path in sorted(md_paths, key=lambda p: p.count("/")):
                if Path(path).parent.name == skill_id:
                    chosen = path
                    break
        if chosen is None:
            raise SkillError("Could not find SKILL.md")
    else:
        if len(md_paths) != 1:
            raise SkillError("zip must contain exactly one SKILL.md")
        chosen = md_paths[0]
    sliced = filter_skill_files(slice_skill_root(files, chosen))
    parsed = parse_skill_md(_decode_md(sliced["SKILL.md"]), slug=skill_id)
    return parsed["name"], sliced


def parse_upload(filename: str, data: bytes) -> tuple[str, dict[str, bytes]]:
    name = (filename or "").lower()
    if name.endswith(".zip"):
        raw = files_from_zip(data, max_compressed=MAX_ZIP)
        return extract_skill_files(raw)
    if name.endswith(".md") or (filename or "") in ("SKILL.md", "skill.md"):
        text = _decode_md(data)
        parsed = parse_skill_md(text)
        files = {"SKILL.md": text.encode("utf-8")}
        validate_files(files)
        return parsed["name"], files
    raise SkillError("upload a .zip or SKILL.md")


def _safe_https(url: str, hosts: set[str]) -> tuple[str, str]:
    """(clean url, the vetted IP to connect to)."""
    clean = public_http_url(url, https_only=True)
    if not clean:
        raise SkillError("invalid url")
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in hosts:
        raise SkillError("invalid url")
    addrs = public_ips(host, parsed.port or 443)
    if not addrs:
        raise SkillError("invalid url")
    return clean, addrs[0]


def _site_token(value: str) -> str:
    """The site's own API token, only for requests this server sends itself:
    never through a user's machine."""
    from .search import egress

    return "" if egress.current() else (value or "").strip()


_github_user: contextvars.ContextVar[int | None] = contextvars.ContextVar("fuse_skills_github_user", default=None)


def _github_cap() -> int:
    return 400 if (settings.github_token or "").strip() else 40


def _github_user_cap() -> int:
    """One user's share of the hourly GitHub budget, so nobody drains it for all."""
    return 100 if (settings.github_token or "").strip() else 15


def _take_github() -> None:
    # The user's own bucket first: a refused request must not spend the shared one.
    uid = _github_user.get()
    if uid is not None and not limiter.allow(f"skills-github:{uid}", _github_user_cap(), 3600):
        raise SkillError("Install rate limit reached. Try again shortly.", 429)
    if not limiter.allow("skills-github:global", _github_cap(), 3600):
        raise SkillError("Install rate limit reached. Try again shortly.", 429)


async def _http_get(url: str, *, hosts: set[str], headers: dict | None = None, timeout: float = 8.0,
                    busy: str = "Search is busy. Try again shortly."):
    import asyncio

    import httpx

    # DNS checks block; keep them off the event loop.
    clean, ip = await asyncio.to_thread(_safe_https, url, hosts)
    hdrs = {"User-Agent": "Fuse/skills", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    # Connect to the IP just checked, not a second lookup a rebinding name
    # could answer differently.
    parsed = urlparse(clean)
    hdrs["Host"] = parsed.netloc
    try:
        from .search import egress
        from .search.client import CappedTransport

        # The transport bounds inflated bytes too: aiter_bytes alone would let
        # httpx decompress a gzip bomb before the size check runs.
        via = egress.current()
        transport = CappedTransport(MAX_ZIPBALL + 1)
        if via:
            transport = CappedTransport(MAX_ZIPBALL + 1, inner=egress.ConnectorTransport(*via, MAX_ZIPBALL + 1))
        # httpx timeouts are per read; a server trickling bytes would never
        # hit them, so the whole request also gets a deadline.
        async with asyncio.timeout(timeout * 4), \
                httpx.AsyncClient(timeout=timeout, follow_redirects=False, http2=False, transport=transport) as client:
            # Stream with a byte cap: size checks after a full buffered read
            # come too late to protect memory.
            async with client.stream("GET", pin_https_url(clean, ip), headers=hdrs,
                                     extensions={"sni_hostname": parsed.hostname}) as resp:
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_ZIPBALL:
                        raise SkillError("repository archive too large")
                # Body is already decoded: drop framing headers so httpx does
                # not decode it a second time.
                kept = [(k, v) for k, v in resp.headers.multi_items()
                        if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
                return httpx.Response(resp.status_code, headers=kept, content=bytes(body), request=resp.request)
    except (httpx.HTTPError, TimeoutError) as exc:
        logger.warning("skills http error: %s", type(exc).__name__)
        raise SkillError(busy, 503) from exc


def _map_catalog_hit(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    source = str(item.get("source") or "")
    skill_id = str(item.get("skillId") or item.get("slug") or item.get("name") or "")
    if not valid_github_source(source) or not skill_id:
        return None
    ident = str(item.get("id") or f"{source}/{skill_id}")
    try:
        installs = int(item.get("installs") or 0)
    except (TypeError, ValueError):
        installs = 0
    return {
        "id": ident,
        "skillId": skill_id,
        "name": str(item.get("name") or skill_id),
        "source": source,
        "installs": installs,
        "url": f"https://skills.sh/{source}/{skill_id}",
    }


async def catalog_search(query: str) -> dict:
    q = (query or "").strip()
    if len(q) < 2 or len(q) > 80:
        raise SkillError("query must be 2–80 characters")
    from .search import egress

    # Per exit: what one user's machine answered is not served to another.
    key = f"{egress.key()}|{q.lower()}"
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]
    token = _site_token(settings.skills_sh_token)
    if token:
        url = f"https://skills.sh/api/v1/skills/search?q={quote(q)}"
        headers = {"Authorization": f"Bearer {token}"}
    else:
        url = f"https://skills.sh/api/search?q={quote(q)}"
        headers = None
    resp = await _http_get(url, hosts=_SKILLS_HOSTS, headers=headers)
    if resp.status_code == 429:
        raise SkillError("Search is busy. Try again shortly.", 503)
    if resp.status_code in (401, 403):
        raise SkillError("Search is busy. Try again shortly.", 502)
    if resp.status_code >= 500:
        raise SkillError("Search is busy. Try again shortly.", 503)
    if resp.status_code != 200:
        raise SkillError("Search is busy. Try again shortly.", 502)
    try:
        payload = resp.json()
    except Exception as exc:
        raise SkillError("Search is busy. Try again shortly.", 502) from exc
    if not isinstance(payload, dict):
        raise SkillError("Search is busy. Try again shortly.", 502)
    rows = payload.get("skills") or payload.get("data") or []
    skills = []
    if isinstance(rows, list):
        for item in rows:
            mapped = _map_catalog_hit(item)
            if mapped:
                skills.append(mapped)
    out = {"query": q, "skills": skills}
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = (now, out)
    return out


async def _github_get(url: str, *, accept: str = "application/vnd.github+json", timeout: float = 12.0):
    _take_github()
    headers = {"User-Agent": "Fuse/skills", "Accept": accept}
    token = _site_token(settings.github_token)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = await _http_get(url, hosts=_GH_HOSTS, headers=headers, timeout=timeout,
                           busy="Install failed. Try again shortly.")
    if resp.status_code in (403, 429):
        raise SkillError("Install rate limit reached. Try again shortly.", 429)
    return resp


async def _follow_github(resp) -> bytes | None:
    if resp.status_code in (301, 302, 303, 307, 308):
        loc = resp.headers.get("location") or ""
        _take_github()
        headers = {"User-Agent": "Fuse/skills", "Accept": "application/vnd.github+json"}
        token = _site_token(settings.github_token)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            resp = await _http_get(loc, hosts=_GH_HOSTS, headers=headers, timeout=20.0,
                                   busy="Install failed. Try again shortly.")
        except SkillError as exc:
            if exc.status_code != 400:
                raise
            raise SkillError(f"Could not find SKILL.md in the repository archive: {exc.detail}") from exc
    if resp.status_code in (403, 429):
        raise SkillError("Install rate limit reached. Try again shortly.", 429)
    if resp.status_code != 200:
        return None
    data = resp.content
    if len(data) > MAX_ZIPBALL:
        raise SkillError("repository archive too large")
    return data


def _github_json(resp):
    if resp.status_code != 200 or resp.headers.get("link"):
        raise SkillError("incomplete GitHub listing")
    try:
        return resp.json()
    except ValueError as exc:
        raise SkillError("invalid GitHub listing") from exc


async def _fallback_contents(source: str, branch: str, skill_id: str) -> dict[str, bytes]:
    """Find the skill, then require a complete listing of each of its folders.
    The recursive repo tree can be truncated; it is only a hint for discovery."""
    repo = f"https://api.github.com/repos/{quote(source)}"
    contents = f"{repo}/contents"
    ref = f"?ref={quote(branch, safe='')}"
    tree = await _github_get(f"{repo}/git/trees/{quote(branch, safe='')}?recursive=1")
    paths = [layout.format(id=skill_id) for layout in (*LAYOUTS, "SKILL.md")]
    if tree.status_code == 200:
        data = _github_json(tree)
        entries = data.get("tree") if isinstance(data, dict) else None
        if isinstance(entries, list) and len(entries) <= MAX_LOOSE_FILES and not data.get("truncated"):
            present = {item["path"] for item in entries if isinstance(item, dict) and isinstance(item.get("path"), str)}
            paths = [p for p in paths if p in present]
    for md in paths:
        response = await _github_get(f"{contents}/{quote(md)}{ref}")
        if response.status_code == 404:
            continue
        metadata = _github_json(response)
        if not isinstance(metadata, dict) or metadata.get("path") != md or metadata.get("type") != "file":
            raise SkillError("invalid GitHub skill file")
        break
    else:
        raise SkillError("Could not find SKILL.md")

    root = md[:-len("SKILL.md")]
    pending = [root]
    sizes = {}
    total = listed = 0
    directories = 1
    while pending:
        prefix = pending.pop()
        directory = "/" + quote(prefix[:-1]) if prefix else ""
        response = await _github_get(f"{contents}{directory}{ref}")
        items = _github_json(response)
        # GitHub caps a Contents listing at 1,000 entries, without a next page.
        if not isinstance(items, list) or not items or len(items) >= 1000:
            raise SkillError("incomplete GitHub listing")
        listed += len(items)
        if listed > MAX_LOOSE_FILES:
            raise SkillError("too many files")
        children = {}
        for item in items:
            name = item.get("name") if isinstance(item, dict) else None
            if (not isinstance(name, str) or _safe_rel(name, max_depth=0) != name or name in children
                    or item.get("path") != prefix + name):
                raise SkillError("invalid GitHub skill path")
            children[name] = item
        if prefix != root and "SKILL.md" in children:
            continue  # another skill, as in slice_skill_root
        if prefix == root and ("SKILL.md" not in children or children["SKILL.md"].get("type") != "file"
                               or children["SKILL.md"].get("sha") != metadata.get("sha")):
            raise SkillError("incomplete GitHub listing")
        for name, item in children.items():
            if name.startswith("."):
                continue
            path = prefix + name
            if item.get("type") == "dir":
                _safe_rel(path[len(root):], max_depth=MAX_DEPTH - 1)
                directories += 1
                if directories > MAX_FILES:
                    raise SkillError("too many folders")
                pending.append(path + "/")
                continue
            if item.get("type") != "file" or item.get("submodule_git_url"):
                raise SkillError("invalid GitHub skill file")
            if Path(name).suffix.lower() not in ALLOWED_EXT:
                continue
            if len(sizes) >= MAX_FILES:
                raise SkillError("too many files")
            size = item.get("size")
            if type(size) is not int or size < 0 or size > MAX_FILE:
                raise SkillError("skill file too large")
            total += size
            if total > MAX_UNCOMPRESSED:
                raise SkillError("skill too large")
            sizes[path] = size

    # Never send credentials to a download_url from the listing. Derive
    # every URL from the requested repo, ref and validated child path.
    files = {}
    for path, size in sizes.items():
        _take_github()
        raw = await _http_get(f"https://raw.githubusercontent.com/{quote(source)}/{quote(branch)}/{quote(path)}",
                              hosts={"raw.githubusercontent.com"}, timeout=12.0,
                              busy="Install failed. Try again shortly.")
        if raw.status_code in (403, 429):
            raise SkillError("Install rate limit reached. Try again shortly.", 429)
        if raw.status_code != 200 or len(raw.content) != size:
            raise SkillError("incomplete GitHub skill file")
        files[path] = raw.content
    return files


async def fetch_github_skill(source: str, skill_id: str, *, user_id: int) -> dict[str, bytes]:
    token = _github_user.set(int(user_id))
    try:
        return await _fetch_github_skill(source, skill_id)
    finally:
        _github_user.reset(token)


async def _fetch_github_skill(source: str, skill_id: str) -> dict[str, bytes]:
    if not valid_github_source(source):
        raise SkillError("invalid source")
    if skill_id in (".", "..") or not (NAME_RE.fullmatch(skill_id or "") or re.fullmatch(r"[A-Za-z0-9._-]{1,64}", skill_id or "")):
        raise SkillError("invalid skill")
    owner, repo = source.split("/")
    meta = await _github_get(f"https://api.github.com/repos/{quote(owner)}/{quote(repo)}")
    if meta.status_code == 404:
        raise SkillError("repository not found", 404)
    if meta.status_code != 200:
        raise SkillError("Could not find SKILL.md")
    try:
        body = meta.json()
    except Exception as exc:
        raise SkillError("Could not find SKILL.md") from exc
    if not isinstance(body, dict):
        raise SkillError("Could not find SKILL.md")
    branch = str(body.get("default_branch") or "main")
    if _safe_rel(branch, max_depth=16) != branch:
        raise SkillError("invalid GitHub branch")
    zip_resp = await _github_get(
        f"https://api.github.com/repos/{quote(owner)}/{quote(repo)}/zipball/{quote(branch)}",
        accept="application/vnd.github+json",
        timeout=20.0,
    )
    archive = await _follow_github(zip_resp)
    if archive is None:
        files = await _fallback_contents(source, branch, skill_id)
    else:
        raw = files_from_zip(archive, max_compressed=MAX_ZIPBALL, loose=True)
        # GitHub zipball prefixes entries with repo-hash/
        files = {path.split("/", 1)[-1]: blob for path, blob in raw.items()}
    slug, sliced = extract_skill_files(files, skill_id=skill_id)
    if slug != skill_id and skill_id.lower() != slug:
        # Allow display-name mismatch only if frontmatter name equals skill_id after parse
        parsed = parse_skill_md(sliced["SKILL.md"].decode("utf-8"))
        if parsed["name"] != skill_id and parsed["name"] != slug:
            raise SkillError("Could not find SKILL.md")
    return sliced
