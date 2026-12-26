"""One worker, many threads: serialize a chat, reserve capacity across chats."""
from __future__ import annotations

from contextlib import contextmanager
import threading

from . import db
from .chat_schema import ChatValidationError


class ThreadAdmissions:
    """Hold through COMMIT. Assistant history clear takes the exclusive form
    across chats: it discovers the thread only after excluding admissions."""

    def __init__(self):
        self._condition = threading.Condition()
        self._busy = set()
        self._clearing = 0

    @contextmanager
    def thread(self, thread_id):
        with self._condition:
            self._condition.wait_for(lambda: not self._clearing and thread_id not in self._busy)
            self._busy.add(thread_id)
        try:
            yield
        finally:
            with self._condition:
                self._busy.remove(thread_id)
                self._condition.notify_all()

    def __enter__(self):
        self._condition.acquire()
        self._clearing += 1
        self._condition.wait_for(lambda: not self._busy)

    def __exit__(self, *exc):
        self._clearing -= 1
        self._condition.notify_all()
        self._condition.release()


threads = ThreadAdmissions()
_budget_lock = threading.Lock()
_pending: dict[str, tuple[int, bool]] = {}


def in_progress(user_id, run_id):
    """Two continuations of the same leg must not queue behind one another:
    the first could finish while the second waited, admitting it twice."""
    with _budget_lock:
        return _pending.get(run_id, (None,))[0] == user_id


@contextmanager
def reserve(user_id, run_id, *, child=False):
    """Before opening the write transaction, take a fresh, non-locking read.
    Its REPEATABLE READ snapshot would otherwise miss concurrent admissions.
    Union by id: COMMIT can land just before a reservation is released.
    Yield a refusal rather than raising so a turn retry can return its receipt.
    """
    from . import chat_children

    user_id = int(user_id)
    reserved = False
    try:
        with db.tx() as conn, _budget_lock:
            live = {row["id"]: (row["user_id"], row["active_parent_thread"] is not None)
                    for row in conn.execute("SELECT id,user_id,active_parent_thread FROM chat_runs "
                                            "WHERE status IN ('queued','running')")}
            for ident, slot in _pending.items():
                live.setdefault(ident, slot)
            mine = [root for uid, root in live.values() if uid == user_id]
            refusal = None
            if run_id in _pending:
                refusal = ChatValidationError("this run is already being admitted", 409)
            elif not child and sum(mine) >= 20:
                refusal = ChatValidationError("maximum of 20 active runs reached", 409)
            elif not child and sum(root for _, root in live.values()) >= chat_children.LIVE_ROOT_RUNS:
                refusal = ChatValidationError("chat generation capacity reached; try again shortly", 429)
            elif child and len(mine) >= chat_children.LIVE_USER_RUNS:
                refusal = ChatValidationError(f"maximum of {chat_children.LIVE_USER_RUNS} live agents for this user reached", 409)
            elif len(mine) >= chat_children.LIVE_USER_RUNS or len(live) >= chat_children.LIVE_PROCESS_RUNS:
                kind = "agent" if child else "chat"
                refusal = ChatValidationError(f"{kind} generation capacity reached; try again shortly", 429)
            else:
                _pending[run_id] = (user_id, not child)
                reserved = True
        yield refusal
    finally:
        if reserved:
            with _budget_lock:
                del _pending[run_id]
