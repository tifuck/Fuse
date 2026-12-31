"""Dispatch only explicit call directions through the chat's durable inboxes."""
from __future__ import annotations

import asyncio
import hashlib
import time

from . import chat_admission, chat_queue, chat_run_state, chat_runs, chat_tx, chats, hosts
from .async_work import durable_call

# Serialize retries even before a blank chat has an id. The command receipt
# survives disconnects and restarts, independently of the queue's :turn id.
_deliveries = chat_admission.ThreadAdmissions()


def _stage(user_id, snapshot, settings, mode, text, ident):
    pk, public = snapshot.get("pk"), snapshot.get("thread_id")
    root = snapshot.get("root_id")
    if ("pk" not in snapshot or "thread_id" not in snapshot or (pk is None) != (public is None)
            or (pk is not None and (type(pk) is not int or pk <= 0 or not public)) or (pk is None and root)):
        raise chats.ChatValidationError("invalid call target", 409)
    target = {key: snapshot.get(key) for key in ("kind", "host_id", "project_id")}
    binding = {"public_id": public, **target}
    ids = (target["host_id"], target["project_id"])
    if (target["kind"] not in ("chat", "project") or (target["kind"] == "chat" and ids != (None, None))
            or (target["kind"] == "project" and not all(type(i) is int and i > 0 for i in ids))):
        raise chats.ChatValidationError("invalid chat binding", 409)
    if pk is None and any(settings.get(k, v) != v for k, v in target.items()):
        raise chats.ChatValidationError("chat binding changed", 409)
    if mode == "steer":
        if not pk or not root or snapshot.get("waiting"):
            raise chats.ChatValidationError("no available active run to steer", 409)
        chat_run_state.steer_turn(user_id, pk, text, ident, expected_root=root, binding=binding)
        return {"thread_id": public, "status": "steered"}, False

    options = {key: settings.get(key) for key in ("tools", "context", "reasoning_effort")}
    options["model"] = settings.get("model") or snapshot.get("model")
    with chat_tx.transaction() as conn:
        # Lock before taking the ledger snapshot, as in chat_queue.put.
        if pk is not None:
            thread = chat_queue.lock_target(conn, user_id, pk)
            chat_queue.check_binding(conn, user_id, thread, binding)
        identity = ["call", mode, pk, binding, text, options, settings.get("memory_off")]
        fingerprint, previous = chat_tx.command(conn, user_id, ident, identity)
        if previous is not None:
            if pk is None:
                thread = chat_queue.lock_target(conn, user_id, previous["pk"])
                chat_queue.check_binding(conn, user_id, thread, {**target, "public_id": previous["thread_id"]})
            return previous, False
        if pk is None:
            pk = chats.create_thread(user_id, **target, model=options["model"] or "", tools=options["tools"],
                                     context=options["context"] or "", memory_off=settings.get("memory_off"),
                                     _turn_conn=conn)
            binding["public_id"] = public = chats.public_id_for(pk, conn)
            if target["kind"] == "project":
                hosts.projects_changed(conn, user_id)
            chat_tx.thread_event(conn, user_id, pk)
        # Behind a live run its open permission is no obstacle: admission
        # (chat_queue.eligible) looks again when the turn would start.
        hold = mode == "save" or (not root and (snapshot.get("waiting") or chat_queue.waiting(conn, user_id, pk)))
        item = chat_queue.SAVED_PREFIX + ident.removeprefix(chat_queue.CALL_PREFIX) if mode == "save" else ident
        raw = {"id": item, "text": text, "created": time.time_ns() // 1_000_000, **options}
        held = chat_queue.put(user_id, pk, raw, _conn=conn, _binding=binding, _hold=hold)
        if held is None:
            raise chats.ChatValidationError("call message already settled", 409)
        status = "saved" if mode == "save" else "held" if held else "queued"
        receipt = {"pk": pk, "thread_id": public, "status": status}
        chat_tx.remember(conn, user_id, ident, fingerprint, receipt)
        return receipt, True


def _dispatch(user_id, snapshot, settings, mode, text, ident):
    with _deliveries.thread((user_id, ident)):
        return _stage(user_id, snapshot, settings, mode, text, ident)


async def deliver(user_id: int, snapshot: dict, settings: dict, mode: str, text: str, delivery_id: str) -> dict:
    if mode not in ("save", "queue", "steer"):
        raise chats.ChatValidationError("invalid call direction")
    if not chats._text(delivery_id, "delivery_id", 256, strip=True):
        raise chats.ChatValidationError("delivery_id cannot be empty")
    text = chats._text(text, "text", chats.CONTENT_MAX)
    if not text.strip():
        raise chats.ChatValidationError("text cannot be empty")
    ident = chat_queue.CALL_PREFIX + hashlib.sha256(delivery_id.encode()).hexdigest()
    result, fresh = await durable_call(_dispatch, user_id, snapshot, settings, mode, text, ident)
    pk = result.pop("pk", None)
    if result["status"] == "queued":
        async with chat_runs._thread_wake_lock(user_id, pk):
            if fresh:
                await chat_runs.start_queued(user_id, pk)
            sent, held = await asyncio.to_thread(chat_queue.outcome, user_id, pk, ident)
            result["status"] = "sent" if sent else "held" if held else "queued"
    return result
