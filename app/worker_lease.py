"""Fence the serving process by the MariaDB session that acquired its lock."""
import asyncio

LOCK_NAME = "CONCAT('fuse_chat_worker:', DATABASE())"
# None outside the ASGI lifespan (maintenance scripts have no worker).
owner: int | None = None


class LostWorker(RuntimeError):
    pass


def verify(conn) -> None:
    if owner is None:
        return
    # Check through the caller's session, not the lock connection: another
    # process may already own the database before the heartbeat notices.
    row = conn.native(f"SELECT IS_USED_LOCK({LOCK_NAME})").fetchone()
    if row[0] != owner:
        raise LostWorker("This process no longer owns the chat worker lock")


def _check() -> None:
    from . import db

    with db.tx() as conn:
        verify(conn)


async def require() -> None:
    if owner is not None:
        await asyncio.to_thread(_check)
