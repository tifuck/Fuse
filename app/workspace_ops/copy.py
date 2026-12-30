"""copy_file: one file from a host to 1-8 hosts, streamed through Fuse's memory.

Nothing touches Fuse's disk. The source is read in chunks (a connector's
read_binary, or SFTP), and each block goes to every destination (a connector's
write_binary, or SFTP) before the next one is read: written, or on a connector
from CONNECTOR_PIPELINE_VERSION sent with up to WRITE_AHEAD awaiting a reply.
Each destination writes a part file beside its target that is renamed into
place only once its size and sha256 match what was
read. A failed, cancelled or timed-out copy removes its part files; connectors
also drop ones left idle.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import collections
import contextlib
import hashlib
import json
import logging
import ntpath
import posixpath
import shlex
import stat
import sys
import time
import traceback
from uuid import uuid4

from .common import WorkspaceError

logger = logging.getLogger(__name__)

COPY_MAX = 2 * 1024 ** 3
DEST_MAX = 8
# A connector write: 512 KiB of base64 stays under agent_hub.MAX_PAYLOAD_CHARS.
WRITE_CHUNK = 512 * 1024
# read_binary calls a connector source has in flight.
READ_AHEAD = 4
# write_binary chunks a connector destination from CONNECTOR_PIPELINE_VERSION has in flight: it holds one that
# arrives early until those before it land, up to 4 blocks ahead. Older ones take one at a time.
WRITE_AHEAD = 4
CALL_S = 60
COMMIT_S = 300
ABORT_S = 5
COPY_DEADLINE_S = 30 * 60
# Copies moving data at once on this server: each turns ~700 KB frames into
# base64 and JSON on the event loop (~16 ms of loop time per MB). More wait
# for a slot, inside their deadline.
COPY_CONCURRENCY = 3
_copy_slots = asyncio.Semaphore(COPY_CONCURRENCY)
CONNECTOR_COPY_VERSION = (1, 14, 0)
CONNECTOR_PIPELINE_VERSION = (1, 16, 0)
_PROGRESS_S = 0.5
ARCHIVE_HINT = "archive it first (tar czf or zip) and copy the archive"
SPLIT_HINT = ("archive it if it is not one already (tar czf or zip), split the archive into parts under 2 GB "
              "(split -b 1G site.tar.gz site.tar.gz.part-), copy the parts, rebuild it on each destination "
              "(cat site.tar.gz.part-* > site.tar.gz) and unpack it there")


def _human(n: int) -> str:
    size = float(n)
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} bytes" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} bytes"


def _paths(windows: bool):
    return ntpath if windows else posixpath


def _absolute(path: str, windows: bool) -> bool:
    if windows:
        return bool(ntpath.splitdrive(path)[0]) or path.startswith(("\\", "/"))
    return path.startswith("/")


def _base_name(path: str, windows: bool) -> str:
    return _paths(windows).basename(path.rstrip("/\\")) if windows else posixpath.basename(path.rstrip("/"))


def dest_raw(path: str, to_path: str, src_windows: bool, dest_windows: bool, alias: str) -> str:
    """Where a destination writes, before confinement: to_path, else the
    source path; a trailing separator keeps the source's file name."""
    raw = to_path or path
    if not to_path and src_windows != dest_windows:
        if _absolute(path, src_windows):
            kind = "a Windows" if src_windows else "a Linux/macOS"
            raise WorkspaceError(f"{path} is {kind} path and {alias} is not the same OS: pass to_path")
        raw = raw.replace("/", "\\") if dest_windows else raw.replace("\\", "/")
    if raw.endswith(("/", "\\") if dest_windows else "/"):
        raw += _base_name(path, src_windows)
    return raw


class _Leg:
    """One host taking part in the copy."""

    def __init__(self, row, *, bound_host_id, bound_cwd):
        from .. import workspace as ws

        self.row = row
        self.alias = ws._row_alias(row)
        self.host_id = ws._row_id(row)
        self.root = ws.host_root(row, bound_host_id, bound_cwd)
        self.windows = ws._is_windows_row(row)
        self.agent = ws._row_get(row, "auth_type") == "agent"
        self.version = ws._parse_version(ws._row_get(row, "agent_version"))
        self.raw = ""
        self.path = ""


class _CommitUnknown(WorkspaceError):
    def __init__(self, detail):
        super().__init__(f"{detail}; commit outcome unknown. Check the destination before retrying.")


async def _agent_op(leg: _Leg, user_id, op: str, args: dict, seconds: int) -> dict:
    """A connector call whose reply carries a JSON object in `out`."""
    from .. import workspace as ws

    committing = args.get("action") == "commit"
    try:
        data = await ws._agent_call(user_id, leg.host_id, op, args, seconds, enrich=False)
    except Exception as exc:
        if committing:
            raise _CommitUnknown(str(exc) or type(exc).__name__) from exc
        raise
    if not data.get("ok"):
        detail = str(data.get("err") or "").strip() or str(data.get("error") or "").strip() or f"{op} failed"
        raise WorkspaceError(detail[:300])
    try:
        out = json.loads(data["out"]) if "out" in data else data
    except (TypeError, ValueError):
        out = None
    if not isinstance(out, dict):
        error = _CommitUnknown if committing else WorkspaceError
        raise error(f"invalid connector {op} response")
    if not out.get("ok", True):
        raise WorkspaceError(str(out.get("error") or f"{op} failed")[:300])
    return out


def _is_dir_error(detail: str) -> bool:
    return "is a directory" in detail.lower()


def decode_binary(out, limit):
    try:
        if not isinstance(out["data"], str) or len(out["data"]) > 4 * ((limit + 2) // 3):
            raise ValueError
        chunk = base64.b64decode(out["data"], validate=True)
        size, identity, eof = out["size"], out["identity"], out["eof"]
        if type(size) is not int or size < 0 or not identity or type(eof) is not bool or len(chunk) > limit:
            raise ValueError
    except (KeyError, TypeError, ValueError, binascii.Error):
        raise WorkspaceError("invalid connector binary response") from None
    return chunk, size, identity, eof


async def binary_tail(read, limit, first, expected_size, expected_id, changed):
    offset = len(first)
    pending: list[asyncio.Task] = []
    nxt = offset
    try:
        while offset < expected_size:
            while len(pending) < READ_AHEAD and nxt < expected_size:
                pending.append(asyncio.ensure_future(read(nxt, limit)))
                nxt += limit
            chunk, size, identity, eof = await pending.pop(0)
            if size != expected_size or identity != expected_id:
                raise WorkspaceError(changed)
            want = min(limit, expected_size - offset)
            if len(chunk) != want or eof != (offset + want >= expected_size):
                raise WorkspaceError("incomplete connector read")
            offset += len(chunk)
            yield chunk
    finally:
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(BaseException):
                await task


class _AgentSource:
    def __init__(self, leg: _Leg, user_id):
        self.leg, self.user_id = leg, user_id
        self.size = 0
        self.identity = None
        self.first = b""

    async def _read(self, offset: int, limit: int) -> tuple[bytes, int, str, bool]:
        try:
            out = await _agent_op(self.leg, self.user_id, "read_binary",
                                  {"path": self.leg.path, "offset": offset, "limit": limit}, CALL_S)
        except WorkspaceError as exc:
            if _is_dir_error(exc.detail):
                raise WorkspaceError(f"{self.leg.path} is a directory; {ARCHIVE_HINT}") from None
            if "too large" in exc.detail.lower():
                raise WorkspaceError(_too_big(self.leg.path, None)) from None
            raise WorkspaceError(f"cannot read {self.leg.alias}:{self.leg.path}: {exc.detail}") from None
        return decode_binary(out, limit)

    async def open(self) -> int:
        from .. import workspace as ws

        self.limit = ws._BINARY_CHUNK
        self.first, self.size, self.identity, eof = await self._read(0, self.limit)
        want = min(self.limit, self.size)
        if len(self.first) != want or eof != (want >= self.size):
            raise WorkspaceError("incomplete connector read")
        return self.size

    async def chunks(self):
        yield self.first
        changed = f"{self.leg.path} changed while it was being copied; nothing was kept"
        async with contextlib.aclosing(binary_tail(self._read, self.limit, self.first, self.size, self.identity, changed)) as tail:
            async for chunk in tail:
                yield chunk

    async def close(self) -> None:
        return None


async def _ssh_digest(leg, user_id, path):
    from .. import workspace as ws

    quoted = shlex.quote(path)
    command = (f"if command -v sha256sum >/dev/null 2>&1; then sha256sum < {quoted}; "
               f"else shasum -a 256 < {quoted}; fi")
    result = await ws._run_remote(user_id, leg.host_id, command, "~", 120, rate=False, login=False)
    words = result.stdout.split()
    if result.exit_status != 0 or not words or len(words[0]) != 64:
        raise WorkspaceError(f"could not verify SHA-256 for {path}; copy not published")
    return words[0].lower()


class _SshSource:
    def __init__(self, leg: _Leg, user_id):
        self.leg, self.user_id = leg, user_id
        self.lease = self.sftp = self.handle = self.before = None
        self.size = 0

    async def open(self) -> int:
        from .. import workspace as ws

        self.lease = await ws._sftp(self.user_id, self.leg.host_id)
        self.sftp = await self.lease.__aenter__()
        try:
            self.leg.path = await ws._sftp_expand_home(self.sftp, self.leg.path, int(self.leg.host_id))
            if stat.S_ISDIR(getattr(await self.sftp.stat(self.leg.path), "permissions", 0) or 0):
                raise WorkspaceError(f"{self.leg.path} is a directory; {ARCHIVE_HINT}")
            self.handle = await self.sftp.open(self.leg.path, "rb")
            self.before = await self.handle.stat()
        except WorkspaceError:
            raise
        except Exception as exc:
            if ws._sftp_transport_error(exc):
                raise
            raise ws._sftp_error(exc, self.leg.path, "read") from exc
        mode = getattr(self.before, "permissions", 0) or 0
        if stat.S_ISDIR(mode):
            raise WorkspaceError(f"{self.leg.path} is a directory; {ARCHIVE_HINT}")
        if not stat.S_ISREG(mode):
            raise WorkspaceError(f"{self.leg.path} is not a regular file")
        self.size = getattr(self.before, "size", None)
        if type(self.size) is not int or self.size < 0:
            raise WorkspaceError(f"could not determine the size of {self.leg.path}; nothing was copied")
        return self.size

    async def chunks(self):
        from .. import workspace as ws

        done = 0
        while done < self.size:
            try:
                chunk = await self.handle.read(min(WRITE_CHUNK, self.size - done))
            except Exception as exc:
                if ws._sftp_transport_error(exc):
                    raise
                raise ws._sftp_error(exc, self.leg.path, "read") from exc
            if not chunk:
                break
            done += len(chunk)
            yield chunk
        after = await self.handle.stat()
        if done != self.size or ws._content_version(self.before) != ws._content_version(after):
            raise WorkspaceError(f"{self.leg.path} changed while it was being copied; nothing was kept")

    async def close(self) -> None:
        try:
            if self.handle is not None:
                async with asyncio.timeout(ABORT_S):
                    await self.handle.close()
        finally:
            if self.lease is not None:
                await self.lease.__aexit__(*sys.exc_info())


class _AgentDest:
    def __init__(self, leg: _Leg, user_id):
        self.leg, self.user_id = leg, user_id
        self.transfer = uuid4().hex
        self.opened = False
        self.existed = False
        self.old_size = None
        self.pipelined = leg.version >= CONNECTOR_PIPELINE_VERSION
        self.writing: collections.deque[asyncio.Future] = collections.deque()

    async def open(self, size: int) -> None:
        from .. import workspace as ws

        args = {"action": "open", "transfer": self.transfer, "path": self.leg.path, "size": size}
        try:
            out = await _agent_op(self.leg, self.user_id, "write_binary", args, CALL_S)
        except WorkspaceError as exc:
            # Nothing was created when the parent is missing: make it and open once more.
            if not exc.detail.startswith("parent directory does not exist") or not await ws._agent_mkdir_parent(
                    self.user_id, self.leg.host_id, self.leg.path, windows=self.leg.windows):
                raise
            out = await _agent_op(self.leg, self.user_id, "write_binary", args, CALL_S)
        self.opened = True
        self.existed = bool(out.get("existed"))
        self.old_size = out.get("old_size") if type(out.get("old_size")) is int else None

    async def _chunk(self, offset: int, block: str) -> None:
        await _agent_op(self.leg, self.user_id, "write_binary", {
            "action": "chunk", "transfer": self.transfer, "offset": offset,
            "data": block,
        }, CALL_S)

    async def write(self, offset: int, block: str) -> None:
        if not self.pipelined:
            await self._chunk(offset, block)
            return
        # A failed chunk raises here once it is the oldest, or at commit.
        while len(self.writing) >= WRITE_AHEAD:
            await self.writing.popleft()
        self.writing.append(asyncio.ensure_future(self._chunk(offset, block)))

    async def commit(self, size: int, digest: str) -> None:
        while self.writing:
            await self.writing.popleft()
        out = await _agent_op(self.leg, self.user_id, "write_binary",
                              {"action": "commit", "transfer": self.transfer, "sha256": digest}, COMMIT_S)
        self.opened = False
        if out.get("size") != size or str(out.get("sha256") or "").lower() != digest:
            raise _CommitUnknown("connector reported a different size or sha256")

    async def abort(self) -> None:
        writing, self.writing = self.writing, collections.deque()
        for task in writing:
            task.cancel()
        await asyncio.gather(*writing, return_exceptions=True)
        if not self.opened:
            return
        self.opened = False
        with contextlib.suppress(Exception):
            await _agent_op(self.leg, self.user_id, "write_binary",
                            {"action": "abort", "transfer": self.transfer}, ABORT_S)


class _SshDest:
    def __init__(self, leg: _Leg, user_id):
        self.leg, self.user_id = leg, user_id
        self.lease = self.sftp = self.handle = self.attrs = None
        self.tmp = ""
        self.old_digest = None
        self.existed = False
        self.old_size = None

    async def open(self, size: int) -> None:
        import asyncssh

        from .. import workspace as ws
        from ..permissions import in_fuse_temp

        self.lease = await ws._sftp(self.user_id, self.leg.host_id)
        self.sftp = await self.lease.__aenter__()
        path = self.leg.path = await ws._sftp_expand_home(self.sftp, self.leg.path, int(self.leg.host_id))
        try:
            self.attrs = await self.sftp.lstat(path)
        except Exception as exc:
            if ws._sftp_transport_error(exc):
                raise
            if not ws._sftp_missing(exc):
                raise ws._sftp_error(exc, path, "write") from exc
        if self.attrs is not None and not stat.S_ISREG(self.attrs.permissions or 0):
            what = "a directory" if stat.S_ISDIR(self.attrs.permissions or 0) else "not a regular file"
            raise WorkspaceError(f"{path} is {what}; pass a file path")
        self.existed = self.attrs is not None
        # On SFTP v3, two different files can share every reported attribute.
        if self.existed and not getattr(self.attrs, "mtime_ns", None):
            self.old_digest = await _ssh_digest(self.leg, self.user_id, path)
        self.old_size = getattr(self.attrs, "size", None) if self.attrs is not None else None
        paths = ntpath if self.leg.windows else posixpath
        parent = paths.dirname(path)
        tmp = paths.join(parent, f".fuse-copy-{uuid4().hex[:16]}.part")
        mode = (self.attrs.permissions & 0o777) if self.attrs is not None else 0o666
        for attempt in (0, 1):
            try:
                self.handle = await self.sftp.open(tmp, "xb", attrs=asyncssh.SFTPAttrs(permissions=mode))
                self.tmp = tmp
                break
            except Exception as exc:
                if ws._sftp_transport_error(exc):
                    raise
                if attempt or not ws._sftp_missing(exc):
                    raise ws._sftp_error(exc, path, "write") from exc
                if not self.leg.windows and in_fuse_temp(parent, False):
                    await ws._make_fuse_temp_dir(self.user_id, self.leg.host_id, parent, windows=False)
                else:
                    try:
                        await self.sftp.makedirs(parent, exist_ok=True)
                    except Exception as mk_exc:
                        raise ws._sftp_error(mk_exc, parent, "create directory") from mk_exc

    async def write(self, offset: int, block: bytes) -> None:
        from .. import workspace as ws

        try:
            await self.handle.write(block, offset)
        except Exception as exc:
            if ws._sftp_transport_error(exc):
                raise
            raise ws._sftp_error(exc, self.leg.path, "write") from exc

    async def commit(self, size: int, digest: str) -> None:
        import asyncssh

        from .. import workspace as ws

        path = self.leg.path
        handle, self.handle = self.handle, None
        await handle.close()
        if (getattr(await self.sftp.lstat(self.tmp), "size", None)) != size:
            raise WorkspaceError("the written file does not match the source size; it was not kept")
        if await _ssh_digest(self.leg, self.user_id, self.tmp) != digest:
            raise WorkspaceError("the written file does not match the source SHA-256; it was not kept")
        if self.attrs is not None:
            with contextlib.suppress(Exception):
                await self.sftp.chmod(self.tmp, self.attrs.permissions & 0o777)
            uid, gid = getattr(self.attrs, "uid", None), getattr(self.attrs, "gid", None)
            if uid is not None and gid is not None:
                with contextlib.suppress(Exception):
                    await self.sftp.chown(self.tmp, uid, gid)
        try:
            now = await self.sftp.lstat(path)
        except Exception as exc:
            if ws._sftp_transport_error(exc):
                raise
            if not ws._sftp_missing(exc):
                raise ws._sftp_error(exc, path, "write") from exc
            now = None
        if ((now is not None) != self.existed or ws._sftp_version(now) != ws._sftp_version(self.attrs)
                or (self.old_digest is not None and await _ssh_digest(self.leg, self.user_id, path) != self.old_digest)):
            raise WorkspaceError(f"{path} changed during the copy; it was not replaced")
        try:
            if self.existed:
                await self.sftp.posix_rename(self.tmp, path)
            else:
                # Standard SFTP rename, unlike posix_rename, refuses a new arrival.
                await self.sftp.rename(self.tmp, path)
        except asyncssh.SFTPOpUnsupported:
            raise WorkspaceError("server does not support atomic rename; destination unchanged") from None
        except Exception as exc:
            if ws._sftp_transport_error(exc) or isinstance(exc, TimeoutError):
                raise _CommitUnknown(str(exc) or type(exc).__name__) from exc
            raise ws._sftp_error(exc, path, "write") from exc
        self.tmp = ""
        await self._release()

    async def abort(self) -> None:
        try:
            if self.handle is not None:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(ABORT_S):
                        await self.handle.close()
                self.handle = None
            if self.tmp and self.sftp is not None:
                with contextlib.suppress(Exception):
                    await self.sftp.remove(self.tmp)
                self.tmp = ""
        finally:
            await self._release()

    async def _release(self) -> None:
        lease, self.lease = self.lease, None
        if lease is not None:
            with contextlib.suppress(Exception):
                await lease.__aexit__(None, None, None)


def _receipt(dest, error: str, unconfirmed: bool) -> str:
    if error:
        state = "unconfirmed" if unconfirmed else "failed"
        return f"{dest.leg.alias}: {state}: {error}"
    basis = "Based on destination at open, not at commit: " if dest.leg.agent else ""
    if not dest.existed:
        return f"{basis}{dest.leg.alias}: created {dest.leg.path}"
    was = f" (was {_human(dest.old_size)})" if isinstance(dest.old_size, int) else ""
    return f"{basis}{dest.leg.alias}: overwrote {dest.leg.path}{was}"


def _destination_state(dest) -> dict:
    # Connectors replace the target without rechecking its state at commit.
    existed, size = ("existed_at_open", "size_at_open") if dest.leg.agent else ("existed", "old_size")
    state = {existed: dest.existed}
    if isinstance(dest.old_size, int):
        state[size] = dest.old_size
    return state


async def _is_dir(leg: _Leg, user_id, path: str) -> bool:
    """Whether a destination path is an existing directory (best effort, read-only)."""
    from .. import workspace as ws

    if leg.agent:
        info = await ws._agent_probe_file(user_id, leg.host_id, path, windows=leg.windows)
        return bool(info) and info.get("kind") == "dir"
    try:
        lease = await ws._sftp(user_id, leg.host_id)
        async with lease as sftp:
            attrs = await sftp.stat(await ws._sftp_expand_home(sftp, path, int(leg.host_id)))
        return stat.S_ISDIR(getattr(attrs, "permissions", 0) or 0)
    except Exception:
        return False


async def _review(leg: _Leg, user_id, gate, mode, args: dict, *, write: bool) -> tuple[str, str]:
    """(confined path, refusal): the permission gate and the read-only checks for one leg."""
    from .. import hosts, permissions, workspace as ws

    root = leg.root
    if write:
        scope = await asyncio.to_thread(hosts.permission_scope, user_id, leg.host_id, mode=mode)
        if await ws._reaches_read_only(user_id, leg.host_id, scope, [root or "~"], leg.windows):
            return "", f"project is read-only on {leg.alias}"
    resolved = ""
    if gate is not None:
        verdict = await permissions.review(
            tool="copy_file", args=args, user_id=user_id, host_id=leg.host_id, host_alias=leg.alias,
            root=root, windows=leg.windows, gate=gate,
            realpath=lambda paths: ws._realpaths(user_id, leg.host_id, paths),
        )
        if not verdict.allowed:
            return "", verdict.detail
        if verdict.root is not None:
            # Allowed outside the working root: relative targets become absolute first, as for the other tools.
            ws._relax_paths(args, root, leg.windows, "copy_file")
            root = verdict.root
        resolved = verdict.resolved or ""
    path = ws._confine(args["path"], root, windows=leg.windows)
    if write:
        scope = await asyncio.to_thread(hosts.permission_scope, user_id, leg.host_id)
        if await ws._reaches_read_only(user_id, leg.host_id, scope, [resolved or path], leg.windows):
            return "", f"project is read-only on {leg.alias}"
    return path, ""


async def _abort_all(writers) -> None:
    await asyncio.gather(*(asyncio.wait_for(w.abort(), ABORT_S * 2) for w in writers), return_exceptions=True)


async def _cleanup(writers, reader) -> None:
    await _abort_all(writers)
    with contextlib.suppress(Exception):
        await reader.close()


async def _same_file(src: _Leg, dest: _Leg, user_id) -> bool:
    """Whether a destination on the source's host is the source itself (case, ~ and links included)."""
    from .. import workspace as ws

    norm = (lambda p: ntpath.normcase(ntpath.normpath(p))) if src.windows else posixpath.normpath
    if norm(src.path) == norm(dest.path):
        return True
    with contextlib.suppress(Exception):
        reals = await ws._realpaths(user_id, src.host_id, [src.path, dest.path])
        return bool(reals and reals[0] and len(reals) > 1 and norm(reals[0]) == norm(reals[1] or ""))
    return False


def _too_big(path: str, size) -> str:
    what = f" is {_human(size)}" if isinstance(size, int) else " is over 2 GB"
    return f"{path}{what}; copy_file copies up to 2 GB: {SPLIT_HINT}."


def _targets(raw) -> list[str]:
    """to_host as 1-8 distinct aliases."""
    items = [raw] if isinstance(raw, str) else raw
    if (not isinstance(items, list) or not 0 < len(items) <= DEST_MAX
            or not all(isinstance(a, str) and a.strip() for a in items)):
        raise WorkspaceError(f"to_host must be a host alias or a list of 1-{DEST_MAX} host aliases")
    return list(dict.fromkeys(a.strip().lower() for a in items))


async def execute(args: dict, *, user_id: int, mode: str, row, bound_host_id, bound_cwd, gate,
                  on_started=None, on_output=None) -> tuple[str, dict]:
    from .. import workspace as ws
    from ..vault import VaultLocked

    src = _Leg(row, bound_host_id=bound_host_id, bound_cwd=bound_cwd)
    name = "copy_file"

    def fail(detail: str, kind: str = "") -> tuple[str, dict]:
        return detail, ws._error_rec(name, detail, host=src.alias, kind=kind)

    try:
        return await _copy(src, args, user_id=user_id, mode=mode, bound_host_id=bound_host_id,
                           bound_cwd=bound_cwd, gate=gate, on_started=on_started, on_output=on_output)
    except WorkspaceError as exc:
        return fail(exc.detail)
    except VaultLocked:
        return fail("vault locked", "vault_locked")
    except TimeoutError:
        return fail(f"copy did not finish within {COPY_DEADLINE_S // 60} minutes; nothing was kept")
    except Exception as exc:
        failure = ws._host_failure(exc)
        if failure:
            return fail(*failure)
        logger.exception("workspace copy_file failed")
        detail = "Tool failed."
        return detail, ws._error_rec(name, detail, host=src.alias, kind="internal_exception",
                                     extra={"exception": traceback.format_exc(limit=30)})


def _destinations(user_id, aliases):
    from .. import db, workspace as ws

    marks = ",".join("?" for _ in aliases)
    rows = db.fetchall(
        f"SELECT id, user_id, alias, auth_type, agent_version, agent_os, default_cwd FROM user_hosts "
        f"WHERE user_id=? AND disabled=0 AND alias IN ({marks})", (user_id, *aliases),
    )
    found = {row["alias"].lower(): row for row in rows}
    for alias in aliases:
        if alias in ws.RESERVED or alias not in found:
            why = "host alias is not allowed" if alias in ws.RESERVED else "unknown host alias"
            raise WorkspaceError(f"{alias}: {why}; nothing was copied")
    return [found[alias] for alias in aliases]


async def _copy(src: _Leg, args: dict, *, user_id, mode, bound_host_id, bound_cwd, gate, on_started, on_output):
    from .. import secret_scan, workspace as ws

    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        raise WorkspaceError("path must be a nonempty string: the source file")
    to_path = args.get("to_path") or ""
    if not isinstance(to_path, str):
        raise WorkspaceError("to_path must be a string")
    if "to_host" not in args:
        raise WorkspaceError("to_host is required: the destination host alias, or a list of them")
    aliases = _targets(args.get("to_host"))
    rows = await asyncio.to_thread(_destinations, user_id, aliases)
    dests = [_Leg(r, bound_host_id=bound_host_id, bound_cwd=bound_cwd) for r in rows]
    if on_started:
        on_started({"name": "copy_file", "status": "running", "host": src.alias, "cwd": src.root,
                    "project_root": src.root, "platform": "windows" if src.windows else "posix",
                    "path": path, "to_host": aliases, **({"to_path": to_path} if to_path else {})})
    for leg in [src, *dests]:
        if leg.agent and leg.version < CONNECTOR_COPY_VERSION:
            version = ".".join(map(str, CONNECTOR_COPY_VERSION))
            raise WorkspaceError(f"copy_file needs connector {version} or newer on {leg.alias}. "
                                 "It updates itself when idle.")
    base = _base_name(path, src.windows)
    for leg in dests:
        leg.raw = dest_raw(path, to_path, src.windows, leg.windows, leg.alias)

    others = sorted({leg.alias for leg in dests if leg.host_id != src.host_id})
    with ws.host_scope(src.row):
        src.path, refusal = await _review(src, user_id, gate, mode, {
            "path": path, "copy_role": "source", "cross_host": bool(others),
            "content": f"copy_file sends this file to {', '.join(aliases)}",
        }, write=False)
    if refusal:
        raise WorkspaceError(refusal)
    content = f"(binary file copied here by copy_file from {src.alias}:{src.path})"
    for leg in dests:
        with ws.host_scope(leg.row):
            leg.path, refusal = await _review(leg, user_id, gate, mode, {
                "path": leg.raw, "copy_role": "dest", "content": content}, write=True)
        if refusal:
            raise WorkspaceError(f"{leg.alias}: {refusal}; nothing was copied")

    async def directory(leg):
        if to_path and not to_path.endswith(("/", "\\") if leg.windows else "/"):
            return await _is_dir(leg, user_id, leg.path)
        return False

    # Probe only approved paths. The file inside a directory needs its own review.
    directories = await asyncio.gather(*(directory(leg) for leg in dests))
    for leg, is_dir in zip(dests, directories):
        if is_dir:
            with ws.host_scope(leg.row):
                leg.path, refusal = await _review(leg, user_id, gate, mode, {
                    "path": _paths(leg.windows).join(leg.path, base), "copy_role": "dest", "content": content}, write=True)
            if refusal:
                raise WorkspaceError(f"{leg.alias}: {refusal}; nothing was copied")
        if leg.host_id == src.host_id and await _same_file(src, leg, user_id):
            raise WorkspaceError(f"{leg.alias}:{leg.path} is the source file itself; pass another to_path")
        secret_scan.mark_dirty(user_id, leg.host_id)

    reader = (_AgentSource if src.agent else _SshSource)(src, user_id)
    writers = [(_AgentDest if leg.agent else _SshDest)(leg, user_id) for leg in dests]
    errors: dict[int, str] = {}
    committed: set[int] = set()
    committing = False
    unconfirmed = set()
    digest = hashlib.sha256()
    sha = None
    copied = 0
    try:
        async with asyncio.timeout(COPY_DEADLINE_S), _copy_slots:
            size = await reader.open()
            if size > COPY_MAX:
                raise WorkspaceError(_too_big(src.path, size))

            async def each(fn, live):
                # Record each response as it arrives. The deadline may cancel gather
                # while other hosts have already committed or reported errors.
                async def one(w):
                    try:
                        await fn(w)
                    except Exception as exc:
                        if isinstance(exc, _CommitUnknown):
                            unconfirmed.add(id(w))
                        errors[id(w)] = exc.detail if isinstance(exc, WorkspaceError) else (
                            ws._host_failure(exc) or (str(exc) or exc.__class__.__name__, ""))[0]

                results = await asyncio.gather(*(one(w) for w in live), return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
                # Together and short: the healthy destinations wait meanwhile, under their connectors' idle limit.
                await _abort_all(w for w in live if id(w) in errors)

            def live() -> list:
                return [w for w in writers if id(w) not in errors]

            await each(lambda w: w.open(size), live())
            last = 0.0
            pending = bytearray()

            async def flush(block: bytes) -> None:
                nonlocal copied, last
                targets = live()
                encoded = None
                if any(w.leg.agent for w in targets):
                    encoded = (await asyncio.to_thread(base64.b64encode, block)).decode("ascii")
                await each(lambda w: w.write(copied, encoded if w.leg.agent else block), targets)
                copied += len(block)
                if on_output and time.monotonic() - last >= _PROGRESS_S:
                    last = time.monotonic()
                    on_output({"output": f"Copying {_human(copied)} of {_human(size)}"})

            if live():
                async with contextlib.aclosing(reader.chunks()) as chunks:
                    async for piece in chunks:
                        # hashlib lets go of the GIL on large data: off the loop it runs beside it.
                        await asyncio.to_thread(digest.update, piece)
                        pending.extend(piece)
                        while len(pending) >= WRITE_CHUNK:
                            block, pending = bytes(pending[:WRITE_CHUNK]), pending[WRITE_CHUNK:]
                            await flush(block)
                        if not live():
                            break
                    else:
                        sha = digest.hexdigest()
                if pending and live():
                    await flush(bytes(pending))
                if live() and copied != size:
                    raise WorkspaceError(f"read {copied} of {size} bytes from {src.path}; nothing was kept")

                if (live() and isinstance(reader, _SshSource) and not getattr(reader.before, "mtime_ns", None)
                        and await _ssh_digest(src, user_id, src.path) != digest.hexdigest()):
                    raise WorkspaceError(f"{src.path} changed while it was being copied; nothing was kept")

                async def commit(w):
                    try:
                        async with ws._mutation_lock(user_id, w.leg.host_id, w.leg.path, windows=w.leg.windows):
                            await w.commit(size, digest.hexdigest())
                        committed.add(id(w))
                    finally:
                        # A lost reply may still mean the remote rename succeeded.
                        ws.invalidate_agents_cache(user_id, w.leg.host_id, w.leg.path)
                        secret_scan.mark_dirty(user_id, w.leg.host_id)

                committing = True
                await each(commit, live())
    except TimeoutError:
        if not committing:
            raise
        for w in writers:
            if id(w) not in committed and id(w) not in errors:
                unconfirmed.add(id(w))
                errors[id(w)] = _CommitUnknown("copy timed out").detail
    finally:
        # Part files go and the source closes even when the call is stopped meanwhile.
        cleanup = asyncio.ensure_future(_cleanup(writers, reader))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await asyncio.wait({cleanup}, timeout=ABORT_S * 3)
            raise

    head = f"Copied {_base_name(src.path, src.windows)} ({_human(size)}, sha256 {sha}) from {src.alias}:{src.path}"
    if not committed:
        status = "No confirmed copy of" if unconfirmed else "Did not copy"
        head = f"{status} {src.alias}:{src.path} ({_human(size)})"
    lines = [head, *(_receipt(w, errors.get(id(w), ""), id(w) in unconfirmed) for w in writers)]
    text = "\n".join(lines)
    rec = {
        "name": "copy_file", "status": "done" if not errors else "error", "host": src.alias, "host_id": src.host_id,
        "cwd": src.root, "path": src.path, "to_host": aliases, "bytes": size,
        **({"sha256": sha} if sha is not None else {}),
        "dests": [{"host": w.leg.alias, "path": w.leg.path, "status": "error" if id(w) in errors else "done",
                   **({"error": errors[id(w)][:400]} if id(w) in errors else _destination_state(w))}
                  for w in writers],
        "output": text, "preview": text[:800], "promote_path": "",
    }
    if to_path:
        rec["to_path"] = to_path
    if errors:
        failed = [w.leg.alias for w in writers if id(w) in errors and id(w) not in unconfirmed]
        unsure = [w.leg.alias for w in writers if id(w) in unconfirmed]
        rec["error"] = "; ".join(filter(None, [
            f"copy failed on {', '.join(failed)}" if failed else "",
            f"copy unconfirmed on {', '.join(unsure)}" if unsure else "",
        ]))
    return text, rec
