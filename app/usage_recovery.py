"""Retry accounting, never generation. One worker owns the data directory and DB.

An attempt's receipt commits with all its counters. A lost COMMIT reply is
therefore safe to reconcile, even after a restart. Only failed writes need
an on-disk queue; the normal path adds one insert and batches receipt GC.
"""
import asyncio
import json
import logging
import os
import threading
from uuid import uuid4

from . import crypto, db
from .config import ROOT
from .database_errors import is_lock_conflict
from .mysql_compat import PoolExhausted

logger = logging.getLogger(__name__)
_DIRECTORY = ROOT / "data" / "pending-usage"
_PREFIX = "usage-receipt:"
_lock = threading.Lock()
_pending = {}
_saving = set()
_settled = set()
_unreadable = False
_draining = threading.Lock()


def _sync_dir():
    fd = os.open(_DIRECTORY, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save(ident, event):
    _DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _DIRECTORY / ident
    tmp = path.with_suffix(".tmp")
    payload = crypto.encrypt(json.dumps([ident, event], separators=(",", ":")))
    try:
        with tmp.open("x") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
        _sync_dir()
    finally:
        tmp.unlink(missing_ok=True)


def recover():
    """Before serving: fence affected loans immediately, replay off the boot path."""
    global _unreadable
    _unreadable = False
    try:
        paths = list(_DIRECTORY.iterdir())
    except FileNotFoundError:
        paths = []
    except OSError:
        logger.exception("Cannot inspect pending usage; capped lending paused")
        _unreadable = True
        return
    for path in paths:
        try:
            ident, event = json.loads(crypto.decrypt(path.read_text()))
            if (ident != path.stem or event["receipt"] != _PREFIX + ident
                    or not isinstance(event["at"], str) or not {"source_id", "credential_id", "user_id"} <= event.keys()):
                raise ValueError("Invalid pending usage receipt")
            if path.suffix == ".tmp":
                path.replace(_DIRECTORY / ident)
            _pending[ident] = event
        except Exception:
            logger.exception("Unreadable pending usage; capped lending paused")
            _unreadable = True
    # A restart can land between the successful commit and receipt collection.
    if not _unreadable:
        for row in db.fetchall("SELECT key FROM schema_meta WHERE key LIKE ?", (_PREFIX + "%",)):
            key = row["key"]
            if key[len(_PREFIX):] not in _pending:
                _settled.add(key)


def uncertain(source_id, scope, owner, user_id, caps):
    if not (caps["person"] or caps["total"]):
        return False
    today = db.now()[:10]
    with _lock:
        return _unreadable or any(
            e["source_id"] == source_id and e["at"][:10] == today and e["user_id"] != owner
            and (scope is None or e["credential_id"] in scope)
            and (caps["total"] or e["user_id"] == user_id) for e in _pending.values()
        )


def record(user_id, source_id, credential_id, model, usage, **kwargs):
    ident = uuid4().hex
    event = dict(user_id=user_id, source_id=source_id, credential_id=credential_id, model=model,
                 usage=usage, at=db.now(), receipt=_PREFIX + ident, **kwargs)
    try:
        try:
            db.record_usage(**event)
        except Exception as exc:
            if not is_lock_conflict(exc) and not isinstance(exc, PoolExhausted):
                raise
            logger.warning("Usage write hit %s; retrying once", type(exc).__name__)
            db.record_usage(**event)
    except Exception:
        logger.exception("Usage accounting pending for attempt %s", ident)
        with _lock:
            _pending[ident] = event
            _saving.add(ident)
        try:
            _save(ident, event)
        except Exception:
            logger.critical("Usage attempt %s is only retained in memory", ident, exc_info=True)
        finally:
            with _lock:
                _saving.remove(ident)
        return False
    with _lock:
        _settled.add(event["receipt"])
    return True


def _reconcile():
    from .sources import pool_policy

    with _lock:
        keys = list(_settled)
        batch = []
        for key, value in _pending.items():
            if key not in _saving:
                batch.append((key, value))
                if len(batch) == 64:
                    break
    for i in range(0, len(keys), 256):
        page = keys[i:i + 256]
        db.execute(f"DELETE FROM schema_meta WHERE key IN ({','.join('?' for _ in page)})", tuple(page))
        with _lock:
            _settled.difference_update(page)
    for ident, event in batch:
        try:
            db.record_usage(**event, replay=True)
            path = _DIRECTORY / ident
            path.unlink(missing_ok=True)
            if _DIRECTORY.exists():
                _sync_dir()
        except Exception:
            logger.exception("Usage attempt %s still pending", ident)
            with _lock:
                _pending[ident] = _pending.pop(ident)
            continue
        with _lock:
            pool_policy._use_cache.pop(event["source_id"], None)
            del _pending[ident]
            _settled.add(event["receipt"])
    if _pending or _unreadable:
        raise RuntimeError("Usage reconciliation pending")


def drain():
    # A timed-out refresh's worker may still be finishing its DB call.
    if not _draining.acquire(blocking=False):
        raise RuntimeError("Usage reconciliation already running")
    try:
        _reconcile()
    finally:
        _draining.release()


async def reconcile():
    await asyncio.to_thread(drain)
