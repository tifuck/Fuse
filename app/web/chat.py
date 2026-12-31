from __future__ import annotations

import hashlib
import json
import logging
import asyncio

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from .. import artifacts, call_session, changelog, code_mode, jev, speech, tts, chat_drafts, notices, model_favorites, chat_events, chat_images, chat_queue, chat_runtime, chat_runs, chat_recaps, chat_store, chat_titles, chat_tools, chats, context_compact as ctxmod, db, hosts, permissions as permissions_mod, skills, vault, context_meter, zai_start
from .. import chat_recall, chat_scrollback
from ..config import settings
from ..search import egress
from ..security import limiter
from ..sources import models_union, pool_badge
from .deps import (
    _chat_auth,
    _chat_validation_error,
    _json_object,
    render,
    require_user,
)
from .models import chat_picker

router = APIRouter()
logger = logging.getLogger(__name__)

@router.get("/chat", response_class=HTMLResponse)
async def chat_page(request: Request):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    picker_data = await chat_picker(user)

    def _context():
        from .. import push

        agent_settings = hosts.settings_for(user["id"])
        web = egress.available(user["id"])
        return {
            # The Skills sheet is hidden until opened; static/skills.js reads
            # the full list from /skills/api then (the slash menu has chat_config.skills).
            "skills_bundle": {"lazy": True},
            "chat_config": {
                **picker_data,
                "favorites": model_favorites.list_favorites(user["id"]),
                "preselect": (request.query_params.get("model") or "").strip()[:200],
                "tools": chat_tools.AVAILABLE,
                "context": chats.get_user_context(user["id"]),
                "vault": "unlocked" if vault.unlocked(user["id"]) else "locked",
                "uid": user["id"],
                "ssh_hosts": hosts.has_ssh_hosts(user["id"]),
                "limits": {
                    "context": chats.CONTEXT_MAX,
                    "attachments": chats.ATTACH_MAX,
                    "attachment_chars": chats.ATTACH_DATA_MAX,
                    "attachment_total": chats.ATTACH_TOTAL_MAX,
                },
                "compaction": context_meter.public_config(),
                "skills": skills.index_for_chat(user["id"]),
                "coding": bool(agent_settings.get("agent_coding")),
                # The per-chat code mode switch shows only where run_code can run.
                "code_mode": code_mode.available(),
                "auto": jev.user_can_auto(user["id"]),
                "auto_judge": jev.active_judge(user["id"]),
                "speech": speech.available(),
                "tts": tts.available(),
                "call": call_session.available(),
                "web": web,
                # Until web search is set up, its card asks a while after the
                # page opens, worded by whether there is a machine to pick.
                "web_machines": None if web else len(egress.machines(user["id"])),
                # What static/notifications.js reads at load (/notifications/status
                # on every other page) for a browser holding no subscription.
                "notifications": {"enabled": push.ready(), "vapid": push.vapid_public_key(), "count": push.count_for(user["id"])},
                "permission_defaults": {
                    "chat": agent_settings["default_chat_permissions"],
                    "project": agent_settings["default_project_permissions"],
                },
            },
        }

    return render(request, "chat.html", user, **await asyncio.to_thread(_context))


def _pool_family(type_id: str) -> bool:
    """Whether this provider's models can have the plan meter: those
    sources.pool_badge.preview answers for (a pool, OpenRouter, a key preset
    with a balance route). The page asks /chat/pool only for these."""
    from ..sources import POOL_TYPES, keyed

    return type_id in POOL_TYPES or type_id == "openrouter" or bool(getattr(keyed.preset(type_id), "balance", ""))



@router.get("/chat/sync")
async def chat_sync_snapshot(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err

    def _snapshot():
        from ..chat_threads import _THREAD_LIST_BASE_COLS, archived_counts, running_thread_ids, waiting_thread_ids

        changelog.announce(user["id"])
        zai_start.announce(user["id"])
        with db.tx() as conn:
            conn.execute("BEGIN")
            rows = conn.execute(
                f"""SELECT {_THREAD_LIST_BASE_COLS}
                   FROM chat_threads t
                   LEFT JOIN user_hosts h ON h.id=t.host_id
                   LEFT JOIN user_projects p ON p.id=t.project_id
                   LEFT JOIN chat_schedules s ON s.id=t.schedule_id
                   WHERE t.user_id=? AND t.archived=0 ORDER BY t.updated_at DESC, t.id DESC""",
                (user["id"],),
            ).fetchall()
            account = conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
            high = conn.execute("SELECT cursor FROM chat_event_cursors WHERE user_id=?", (user["id"],)).fetchone()
            live_agents = conn.execute(
                """SELECT COUNT(*) FROM chat_runs
                   WHERE user_id=? AND parent_run_id IS NOT NULL AND status IN ('queued','running')""",
                (user["id"],),
            ).fetchone()[0]
            running = running_thread_ids(user["id"], conn)
            waiting = waiting_thread_ids(user["id"], conn)
            data = {
                "cursor": int(high[0]) if high else 0,
                "threads": [{**chats._view(row), "running": int(row["id"]) in running, "waiting": int(row["id"]) in waiting}
                            for row in rows],
                "context": chats._context_view(account),
                "live_agents": int(live_agents),
                "drafts": chat_drafts.list_drafts(user["id"], conn),
                "favorites": model_favorites.from_prefs(account["pool_prefs"] if account else None),
                "notices": notices.list_open(user["id"], conn),
                # The archive list itself loads when the page first needs it.
                "archived_counts": archived_counts(user["id"], conn),
            }
        data["projects"] = chats.list_sidebar_projects(user["id"])
        return data

    data = await asyncio.to_thread(_snapshot)
    # The snapshot is already taken; the maintenance loop repeats this every minute.
    uid = user["id"]
    if uid not in _sync_tasks:
        task = _sync_tasks[uid] = asyncio.create_task(_reap_and_resume(uid))
        task.add_done_callback(lambda _: _sync_tasks.pop(uid, None))
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


_sync_tasks: dict[int, asyncio.Task] = {}


async def _reap_and_resume(user_id):
    from .. import worker_lease

    try:
        await worker_lease.require()
        await asyncio.to_thread(chat_runs.reap_orphans, user_id)
        await chat_runs.resume_queued(user_id)
    except Exception:
        logger.exception("Chat sync reap/resume failed for user %s", user_id)


def _chat_revision(raw):
    revision = raw.get("expected_revision")
    if type(revision) is not int or revision < 0:
        raise HTTPException(409, "This page is out of date. Refresh before changing the chat.")
    return revision


def _chat_command(raw):
    command = raw.get("command_id")
    if not isinstance(command, str) or not command.strip() or len(command) > 128:
        raise HTTPException(422, "A command_id is required for safe retries.")
    return command


def _chat_public_run(run):
    if not run:
        return None
    thread_id = run.get("thread_id")
    public = chats.public_id_for(thread_id) if thread_id is not None else None
    return {
        "id": run["id"],
        "thread_id": public or thread_id,
        "message_id": run["message_id"],
        "status": run["status"],
        "created_at": run["created_at"],
        "updated_at": run.get("updated_at"),
        "cancel_requested": run["cancel_requested"],
        "resume_count": int(run.get("resume_count") or 0),
        "activity": ((run.get("request") or {}).get("agent") or {}).get("activity"),
    }


def _chat_thread_pk(user, thread_id):
    pk = chats.resolve_thread_pk(user["id"], thread_id)
    if pk is None:
        raise HTTPException(404, "Chat not found")
    return pk


def _chat_public_thread(thread, user=None, pack=False, pk=None):
    public = {**thread, "run": _chat_public_run(thread.get("run"))}
    if user is not None and public.get("messages"):
        if pk is None:
            pk = chats.resolve_thread_pk(user["id"], public["id"])
        public["messages"] = chat_images.link_attachments(pk, public["messages"])
    if pack and "messages" in public:
        public["messages"] = chats.pack_segment_text(public["messages"])
        public["segments_packed"] = True
    return public


def _public_thread_json(thread, user=None, status_code=200, pack=False):
    return _json(_chat_public_thread(thread, user, pack), status_code=status_code)


def _queued_tail(thread, params):
    """A queued turn's reply as a turn's (?tail=1): only the turn's messages,
    when the page says what it holds (have messages at revision base, the
    last one after) and that turn is the only write since."""
    try:
        have, base = int(params.get("have", "")), int(params.get("base", ""))
    except ValueError:
        return thread
    messages = thread["messages"]
    if have < 0 or thread["revision"] != base + 1 or len(messages) != have + 2:
        return thread
    after = messages[have - 1]["id"] if have else None
    if have and after != params.get("after"):
        return thread
    return {**thread, "messages": messages[have:], "messages_from": have, "base_revision": base, "after_id": after}


@router.post("/chat/threads/{thread_id}/turns")
async def chat_turn(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"api-user:{user['id']}", settings.api_rate_per_minute, 60):
        raise HTTPException(429, "Too many requests")
    raw = await _json_object(request)
    if set(raw) - {
        "text",
        "expected_revision",
        "command_id",
        "model",
        "tools",
        "context",
        "attachments",
        "reasoning_effort",
        "invoke_skill",
        "replace_from",
    }:
        raise HTTPException(422, "Unsupported turn fields")
    pk = await asyncio.to_thread(_chat_thread_pk, user, thread_id)
    # ?tail=1: the page splices the turn's own messages into the transcript it
    # holds (static/chat/turns/send.js); without it the reply is the whole
    # thread, read once the run has started.
    tail = request.query_params.get("tail") == "1"
    point = None
    try:
        if tail and request.query_params.get("history") == "1" and raw.get("replace_from") is not None:
            point = await asyncio.to_thread(chat_scrollback.replacement, user["id"], pk, _chat_revision(raw),
                                            raw["replace_from"], _chat_command(raw))
        attachments = await asyncio.to_thread(chat_images.restore_attachments, user["id"], raw.get("attachments"))
        result = await asyncio.to_thread(
            chat_store.start_turn,
            user["id"],
            pk,
            raw.get("text"),
            _chat_revision(raw),
            _chat_command(raw),
            model=raw.get("model"),
            tools=raw.get("tools"),
            context=raw.get("context"),
            attachments=attachments,
            reasoning_effort=raw.get("reasoning_effort"),
            auto_title=True,
            invoke_skill=raw.get("invoke_skill"),
            replace_from=raw.get("replace_from"),
            reply="tail" if tail else None,
        )
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    if result["run"]:
        await chat_runs.start(request, user, result["run"])
        # Claude Code names a session from its first prompt while the turn
        # runs; the sweep skips threads that already have a title.
        chat_titles.notify(pk)
    # Packed like the snapshot (?pack=1).
    pack = request.query_params.get("pack") == "1"

    def _reply():
        thread = result["thread"] or chats.get_thread(user["id"], pk)
        if thread is None:
            raise HTTPException(404, "Chat not found")
        if point and result["run"]:
            result["inverse"] = {"restore": point, "end": result["run"]["message_id"]}
        return _json({**result, "thread": _chat_public_thread(thread, user, pack, pk), "run": _chat_public_run(result["run"])},
                     headers={"Cache-Control": "no-store"})

    return await asyncio.to_thread(_reply)


@router.post("/chat/threads/{thread_id}/queue")
async def chat_queue_put(request: Request, thread_id: str):
    """Hold a queued message on the server. It starts when the running turn
    ends, whether or not a tab is open; when the chat is idle it starts now."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"api-user:{user['id']}", settings.api_rate_per_minute, 60):
        raise HTTPException(429, "Too many requests")
    raw = await _json_object(request)
    if set(raw) - {"id", "text", "attachments", "model", "tools", "context", "reasoning_effort", "priority", "created", "release"}:
        raise HTTPException(422, "Unsupported queue fields")
    pk = await asyncio.to_thread(_chat_thread_pk, user, thread_id)
    try:
        if "attachments" in raw:
            raw["attachments"] = await asyncio.to_thread(chat_images.restore_attachments, user["id"], raw["attachments"])
        sent, held = await chat_runs.queue_message(user["id"], pk, raw, release=raw.get("release") is True)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    pack = request.query_params.get("pack") == "1"

    def _reply():
        thread = chats.get_thread(user["id"], pk) if sent else None
        if thread:
            thread = _queued_tail(thread, request.query_params)
        return _json({"ok": True, "sent": sent, "held": held,
                      "thread": _chat_public_thread(thread, user, pack, pk) if thread else None},
                     headers={"Cache-Control": "no-store"})

    return await asyncio.to_thread(_reply)


@router.get("/chat/threads/{thread_id}/queue")
async def chat_queue_list(request: Request, thread_id: str):
    """The chat's queued messages, for every device that shows it."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    have = set(request.query_params.get("have", "").split(","))

    def _reply():
        return _json({"items": chat_queue.items(user["id"], _chat_thread_pk(user, thread_id), have)}, headers={"Cache-Control": "no-store"})

    return await asyncio.to_thread(_reply)


@router.delete("/chat/threads/{thread_id}/queue/{item_id}")
async def chat_queue_delete(request: Request, thread_id: str, item_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"api-user:{user['id']}", settings.api_rate_per_minute, 60):
        raise HTTPException(429, "Too many requests")
    pk = await asyncio.to_thread(_chat_thread_pk, user, thread_id)
    try:
        await asyncio.to_thread(chat_queue.delete, user["id"], pk, item_id)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    return Response(status_code=204)


@router.post("/chat/history/details")
async def chat_history_details(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    try:
        lines = await asyncio.to_thread(chat_recall.row_details, user["id"], await _json_object(request))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return JSONResponse({"lines": lines}, headers={"Cache-Control": "private, no-store"})


@router.get("/chat/runs/{run_id}/images/{event_id}")
async def chat_run_image(request: Request, run_id: str, event_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    image = await asyncio.to_thread(chat_store.read_file_image, user["id"], run_id, event_id)
    if image is None:
        raise HTTPException(404, "Image unavailable")
    mime, pixels = image
    return Response(pixels, media_type=mime, headers={
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cross-Origin-Resource-Policy": "same-origin",
    })


@router.get("/chat/images/{sha}")
async def chat_image(request: Request, sha: str):
    """A user attachment image a thread view sent as this path (chat_images.link_attachments)."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    image = await asyncio.to_thread(chat_images.attachment_image, user["id"], sha)
    if image is None:
        raise HTTPException(404, "Image unavailable")
    mime, pixels = image
    # The path names the bytes (their sha256), so they never change under it.
    return Response(pixels, media_type=mime, headers={
        "Cache-Control": "private, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cross-Origin-Resource-Policy": "same-origin",
    })


@router.get("/chat/runs/{run_id}")
async def chat_run_get(request: Request, run_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    return await asyncio.to_thread(_chat_run_reply, user, run_id)


def _chat_run_reply(user, run_id):
    run = chat_store.get_run_snapshot(user["id"], run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    req = run.get("request") if isinstance(run.get("request"), dict) else {}
    agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
    parent_description = ""
    if run.get("parent_run_id"):
        parent = chat_store.get_run(user["id"], run["parent_run_id"], transcript=False)
        preq = (parent or {}).get("request") if isinstance((parent or {}).get("request"), dict) else {}
        pagent = preq.get("agent") if isinstance(preq.get("agent"), dict) else {}
        parent_description = str(pagent.get("description") or "")[:200]
    seed = []
    meter = None
    if run.get("parent_run_id"):
        seed = run["display_messages"]
        stored = agent.get("meter") if isinstance(agent.get("meter"), dict) else None
        same_model = stored and stored.get("model") == (req.get("model") or "") and stored.get("limit") and stored.get("used") is not None
        meter = stored if same_model else chat_store.child_context_meter(run)
    return _json(
        {
            "id": run["id"],
            "thread_id": chats.public_id_for(run["thread_id"]) or run["thread_id"],
            "message_id": run["message_id"],
            "event_cursor": run["event_cursor"],
            "replay": run.get("replay") or [],
            "status": run["status"],
            "parent_run_id": run.get("parent_run_id"),
            "root_run_id": run.get("root_run_id"),
            "agent_depth": run.get("agent_depth") or 0,
            "message": run.get("message"),
            "created_at": run["created_at"],
            "updated_at": run["updated_at"],
            "cancel_requested": run["cancel_requested"],
            "cancel_requested_at": str(run.get("cancel_requested_at") or ""),
            "resume_count": int(run.get("resume_count") or 0),
            "has_transcript": bool(run.get("has_transcript")),
            "resumable": bool(
                run["status"] in ("interrupted", "cancelled")
                and run.get("has_transcript")
                and int(run.get("resume_count") or 0) < chat_store.MAX_RESUME_ATTEMPTS
                and not (
                    not run.get("parent_run_id")
                    and db.fetchone(
                        "SELECT 1 FROM chat_runs WHERE thread_id=? AND status IN ('queued','running') AND parent_run_id IS NULL",
                        (run["thread_id"],),
                    )
                )
            ),
            "model": req.get("model") or "",
            "reasoning_effort": req.get("reasoning_effort") or "",
            "next_model": agent.get("next_model") or "",
            "delivery_generation": agent.get("delivery_generation") or "",
            "description": str(agent.get("description") or "")[:200],
            "subagent_type": str(agent.get("subagent_type") or ""),
            "activity": agent.get("activity"),
            "parent_description": parent_description,
            "messages": seed,
            "live_start": run.get("live_start"),
            "compaction": {"meter": meter} if meter else None,
            **chat_store.run_work_fields(run["id"], agent, run.get("message")),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/chat/runs/{run_id}/cancel")
async def chat_cancel(request: Request, run_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    run = await asyncio.to_thread(chat_store.get_run, user["id"], run_id, transcript=False)
    if not run:
        raise HTTPException(404, "Run not found")
    scope = (request.query_params.get("scope") or "").strip().lower()
    # Stop all: the main agent and every running subagent. It still applies
    # when the main agent finished while the user was choosing.
    stop_all = scope == "all" and not run.get("parent_run_id")
    if run["status"] in chat_store.ACTIVE or stop_all:
        force = (request.query_params.get("force") or "").strip().lower() in ("1", "true", "yes")
        if scope == "reply" and not run.get("parent_run_id"):
            # Send now: stop the main agent's reply only; its subagents and
            # background commands keep running and report to the next turn.
            await chat_runs.interrupt_wait(user["id"], run_id)
        else:
            if not run.get("parent_run_id"):
                # Stop means stop: what was queued by the click waits for Send
                # now instead of starting when this run ends (the tab holds its
                # copy too, static/chat/turns/queue.js holdQueueForStop).
                raw = await _json_object(request) if (await request.body()).strip() else {}
                before = raw.get("held_before")
                await asyncio.to_thread(chat_queue.hold, user["id"], run["thread_id"],
                                        before=before if type(before) is int and before >= 0 else None)
            # Child runs default to self: stopping one subagent must not kill the
            # parent turn and its siblings. Root runs keep the tree default.
            tree = scope == "tree" if run.get("parent_run_id") else scope != "self"
            await chat_runs.cancel_wait(user["id"], run_id, tree=tree, force=force, by_user=True, agents=stop_all)
        run = await asyncio.to_thread(chat_store.get_run, user["id"], run_id, transcript=False) or run
    return JSONResponse({"ok": True, "run": await asyncio.to_thread(_chat_public_run, run)}, headers={"Cache-Control": "no-store"})


@router.post("/chat/runs/{run_id}/resume")
async def chat_run_resume(request: Request, run_id: str):
    """User-initiated resume of an interrupted/stopped run from its transcript."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    try:
        # Off the loop: it waits for the admission lock a turn start or spawn
        # holds across its whole transaction, and every stream would wait too.
        run = await asyncio.to_thread(chat_store.resume_run, user["id"], run_id)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    if run and run["status"] == "queued":
        try:
            await chat_runs.start(chat_runs.internal_request(user["id"]), dict(user), run)
        except Exception:
            logger.exception("Resume start failed for %s", run_id)
        run = await asyncio.to_thread(chat_store.get_run, user["id"], run_id, transcript=False) or run
    return JSONResponse({"ok": True, "run": await asyncio.to_thread(_chat_public_run, run)}, headers={"Cache-Control": "no-store"})


@router.put("/chat/runs/{run_id}/model")
async def chat_run_model(request: Request, run_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"api-user:{user['id']}", settings.api_rate_per_minute, 60):
        raise HTTPException(429, "Too many requests")
    raw = await _json_object(request)
    if (set(raw) != {"model", "expected", "generation"}
            or not all(isinstance(value, str) and len(value) <= 200 for value in raw.values())
            or not raw["model"].strip()):
        raise HTTPException(422, "Invalid subagent model selection")
    available = await models_union(user_id=user["id"])
    try:
        await asyncio.to_thread(chat_store.queue_child_model, user["id"], run_id, available=available, **raw)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    return Response(status_code=204)


@router.post("/chat/runs/{run_id}/message")
async def chat_run_message(request: Request, run_id: str):
    """A message the user sent from a subagent's view, for that subagent."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"api-user:{user['id']}", settings.api_rate_per_minute, 60):
        raise HTTPException(429, "Too many requests")
    raw = await _json_object(request)
    if set(raw) - {"text", "attachments"}:
        raise HTTPException(422, "Unsupported message fields")
    if not isinstance(raw.get("text"), str):
        raise HTTPException(422, "text cannot be empty")
    try:
        attachments = await asyncio.to_thread(chat_images.restore_attachments, user["id"], raw.get("attachments"))
        delivery = await asyncio.to_thread(chat_store.message_child, user["id"], run_id, raw["text"], attachments)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    run = await asyncio.to_thread(chat_store.get_run, user["id"], run_id, transcript=False)
    if delivery == "continued" and run and run["status"] == "queued":
        try:
            await chat_runs.start(request, user, run)
        except Exception:
            logger.exception("Subagent continuation start failed for %s", run_id)
        run = await asyncio.to_thread(chat_store.get_run, user["id"], run_id, transcript=False) or run
    return JSONResponse({"ok": True, "delivery": delivery, "run": await asyncio.to_thread(_chat_public_run, run)},
                        headers={"Cache-Control": "no-store"})


@router.delete("/chat/runs/{run_id}/message/{message_id}")
async def chat_run_message_delete(request: Request, run_id: str, message_id: str):
    """Withdraw a message still waiting for the subagent."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"api-user:{user['id']}", settings.api_rate_per_minute, 60):
        raise HTTPException(429, "Too many requests")
    try:
        await asyncio.to_thread(chat_store.cancel_followup, user["id"], run_id, message_id)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    return Response(status_code=204)


@router.post("/chat/threads/{thread_id}/steer")
async def chat_steer(request: Request, thread_id: str):
    """Deliver a user message into a live turn at its next tool boundary.

    The message is a real thread message (visible bubble) and is queued on the
    active root run for mid-turn injection; command_id keeps retries idempotent.
    """
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"api-user:{user['id']}", settings.api_rate_per_minute, 60):
        raise HTTPException(429, "Too many requests")
    raw = await _json_object(request)
    if set(raw) - {"text", "command_id", "attachments"}:
        raise HTTPException(422, "Unsupported steer fields")
    text = raw.get("text")
    if text is not None and not isinstance(text, str):
        raise HTTPException(422, "text cannot be empty")

    def _steer():
        pk = _chat_thread_pk(user, thread_id)
        try:
            attachments = chat_images.restore_attachments(user["id"], raw.get("attachments"))
            return pk, chat_store.steer_turn(user["id"], pk, text, _chat_command(raw), attachments=attachments)
        except chats.ChatValidationError as exc:
            raise _chat_validation_error(exc) from None

    pk, result = await asyncio.to_thread(_steer)
    active = result["thread"].get("run")
    if active and active["status"] == "queued":
        await chat_runs.start(request, user, active)

    def _reply():
        thread = _chat_public_thread(result["thread"], user, pk=pk)
        return _json(
            {
                "ok": True,
                "live": bool(result["thread"].get("run")),
                "injected": True,
                "idempotent": bool(result.get("idempotent")),
                "revision": thread["revision"],
                "run": thread["run"],
                "thread": thread,
            },
            headers={"Cache-Control": "no-store"},
        )

    return await asyncio.to_thread(_reply)


@router.get("/chat/threads")
async def chat_threads(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    q = (request.query_params.get("q") or "").strip()

    def build():
        from ..chat_threads import archived_counts, search_thread_lists

        # The archive alone: /chat/sync omits it, since it is most of a long
        # account's rows and the history drawer must not wait on it.
        if request.query_params.get("archived") == "1":
            return {"archived": chats.list_threads(user["id"], archived=True)}
        # ?counts=1: the Archived button's numbers, after a change the page
        # cannot place without the archive list.
        if request.query_params.get("counts") == "1":
            return {"archived_counts": archived_counts(user["id"])}
        if q:
            threads, archived = search_thread_lists(user["id"], q)
            return {"threads": threads, "archived": archived, "projects": chats.search_projects(user["id"], q)}
        return {
            "threads": chats.list_threads(user["id"], archived=False),
            "archived": chats.list_threads(user["id"], archived=True),
            "projects": chats.list_sidebar_projects(user["id"]),
        }

    # Full lists for a large account take real time; keep them off the event
    # loop that every live stream and socket shares.
    return JSONResponse(await asyncio.to_thread(build), headers={"Cache-Control": "no-store"})


@router.post("/chat/threads")
async def chat_thread_create(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    unknown = set(raw) - {"model", "messages", "title", "context", "tools", "command_id", "kind", "host_id", "project_id",
                          "bypass_permissions", "auto_permissions", "memory_off"}
    if unknown:
        raise HTTPException(422, "Unsupported chat fields")
    for key in ("bypass_permissions", "auto_permissions", "memory_off"):
        if key in raw and not isinstance(raw[key], bool):
            raise HTTPException(422, f"{key} must be true or false")
    if "messages" in raw and not isinstance(raw["messages"], list):
        raise HTTPException(422, "messages must be an array")
    if "tools" in raw:
        try:
            raw["tools"] = chats.parse_thread_tools(raw["tools"], strict=True)
        except chats.ChatValidationError as exc:
            raise _chat_validation_error(exc) from None

    def _create():
        thread = chats.create_thread(
            user["id"],
            model=raw.get("model", ""),
            messages=raw.get("messages", []),
            title=raw.get("title", ""),
            context=raw.get("context", ""),
            tools=raw.get("tools") if "tools" in raw else None,
            command_id=_chat_command(raw),
            kind=raw.get("kind"),
            host_id=raw.get("host_id"),
            project_id=raw.get("project_id"),
            bypass_permissions=raw.get("bypass_permissions"),
            auto_permissions=raw.get("auto_permissions"),
            memory_off=raw.get("memory_off"),
        )
        if request.headers.get("X-Fuse-History") == "1":
            thread["history_start"] = 0
        return _public_thread_json(thread, None, 201)

    try:
        return await asyncio.to_thread(_create)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None


@router.post("/chat/threads/pin-order")
async def chat_threads_pin_order(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    if set(raw) - {"ids", "command_id"}:
        raise HTTPException(422, "Unsupported pin-order fields")
    ids = raw.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > 500 or not all(isinstance(item, str) for item in ids):
        raise HTTPException(422, "ids must be a non-empty list of chat ids")
    try:
        data = await asyncio.to_thread(chats.set_pin_order, user["id"], ids, command_id=_chat_command(raw))
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def _history_window(request):
    try:
        return max(THREAD_TAIL, min(chats.MSG_MAX, int(request.query_params.get("window", THREAD_TAIL))))
    except ValueError:
        raise HTTPException(422, "Invalid history window") from None


@router.get("/chat/threads/{thread_id}/history")
async def chat_older(request: Request, thread_id: str, revision: int, before: int, anchor: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err

    def _load():
        try:
            pk, page = chat_scrollback.page(user["id"], thread_id, revision, before, anchor)
        except chats.ChatValidationError as exc:
            raise _chat_validation_error(exc) from None
        public = _chat_public_thread(page, user, pack=True, pk=pk)
        public.pop("run", None)
        return _json(public, headers={"Cache-Control": "no-store"})

    return await asyncio.to_thread(_load)


@router.get("/chat/threads/{thread_id}")
async def chat_thread_get(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err

    def _cursor_param(name):
        raw = request.query_params.get(name)
        try:
            value = int(raw) if raw is not None else None
            if value is not None and not 0 <= value <= 2**53 - 1:
                raise ValueError
            return value
        except ValueError:
            raise HTTPException(422, "Invalid event cursor") from None

    mark_read = request.query_params.get("peek") != "1"
    observed = _cursor_param("observed_cursor")
    observed_thread = _cursor_param("observed_thread_cursor")
    # Command ids the client still holds in its local send queue.
    queued = [item for item in (request.query_params.get("queued") or "").split(",") if item][:128]
    pack = request.query_params.get("pack") == "1"
    # split: the second line holds only the messages before the first's.
    split = request.query_params.get("stream") == "split"
    stream = split or request.query_params.get("stream") == "1"
    paged = request.query_params.get("history") == "1" or request.headers.get("X-Fuse-History") == "1"
    window = _history_window(request) if paged else 0
    meter_mode = request.query_params.get("meter") if paged else None
    if meter_mode == "only":
        mark_read = False
    early = not window and split and request.query_params.get("early") == "1"
    pages = request.query_params.get("pages") == "1"
    loop = asyncio.get_running_loop()
    first = loop.create_future()

    def send_tail(pk, tail):
        public = _chat_public_thread(tail, user, pack, pk=pk)
        public["compacting"] = chat_runtime.compacting(user["id"], pk)
        loop.call_soon_threadsafe(first.set_result, _json_line(public))

    def _load():
        # Opening a thread is what clears its finished-run badge; get_thread
        # clears it before it builds the view, unchanged answers included.
        thread = chats.get_thread(
            user["id"], thread_id,
            observed_cursor=observed, observed_thread_cursor=observed_thread, queued=queued, mark_read=mark_read,
            tail_size=THREAD_TAIL, on_tail=send_tail if early else None, window=window, meter_mode=meter_mode,
        )
        if not thread:
            raise HTTPException(404, "Chat not found")
        if meter_mode == "only":
            return _json(thread, headers={"Cache-Control": "no-store"})
        if early and len(thread.get("messages", ())) > THREAD_TAIL:
            older = chat_images.link_attachments(chats.resolve_thread_pk(user["id"], thread_id), thread["messages"][:-THREAD_TAIL])
            rest = {key: thread[key] for key in ("id", "revision", "event_cursor", "thread_cursor")}
            rest.update(rest=True, meter=thread["compaction"]["meter"])
            if pack:
                rest["segments_packed"] = True
            return _older_chunks(rest, older, pages)
        pk = chats.resolve_thread_pk(user["id"], thread_id)
        # Not in the stored view: a summary this process is writing now.
        compacting = chat_runtime.compacting(user["id"], pk)
        if thread.get("unchanged"):
            return JSONResponse({**thread, "compacting": compacting}, headers={"Cache-Control": "no-store"})
        # A turn that finished while the view was being built.
        if mark_read and thread.get("unread"):
            chats.mark_thread_read(user["id"], thread_id)
            thread["unread"] = False
        public = {**_chat_public_thread(thread, user, pack, pk=pk), "compacting": compacting}
        # Serialized here too: even the last messages can be megabytes.
        return _thread_stream(public, split) if stream else _json(public, headers={"Cache-Control": "no-store"})

    if not early:
        return await asyncio.to_thread(_load)

    # Never hold the read transaction open on network backpressure. The same
    # worker completes the older rows while the client paints the first line.
    load = asyncio.create_task(asyncio.to_thread(_load))
    await asyncio.wait((load, first), return_when=asyncio.FIRST_COMPLETED)
    if not first.done():
        return await load  # short, unchanged or missing

    async def body():
        try:
            yield first.result()
            chunks = await load
            while (chunk := await asyncio.to_thread(next, chunks, None)) is not None:
                yield chunk
        finally:
            load.cancel()

    return StreamingResponse(body(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})


# Messages in the first line of a streamed thread snapshot. Enough to fill the
# viewport and the fully rendered tail; older turns follow in the second line.
THREAD_TAIL = chat_scrollback.PAGE_SIZE


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _json_line(value) -> bytes:
    return _json_bytes(value) + b"\n"


def _older_chunks(rest, messages, pages):
    # Pack bounded batches off the event loop. Older clients expect one rest
    # line; new ones can decode each page separately and yield between them.
    def rows(batch):
        return chats.pack_segment_text(batch) if rest.get("segments_packed") else batch

    if len(messages) <= THREAD_TAIL:
        yield _json_line({**rest, "messages": rows(messages)})
        return
    if pages:
        meter = rest.pop("meter")
    else:
        yield _json_bytes(rest)[:-1] + b',"messages":['
    for start in range(0, len(messages), THREAD_TAIL):
        batch = rows(messages[start:start + THREAD_TAIL])
        if pages:
            if start + len(batch) == len(messages):
                rest["meter"] = meter
            yield _json_line({**rest, "offset": start, "messages": batch})
        else:
            yield (b"," if start else b"") + _json_bytes(batch)[1:-1]
    if not pages:
        yield b"]}\n"


def _json(value, status_code: int = 200, headers=None) -> Response:
    """JSONResponse's exact body, for replies built off the event loop: a
    transcript can be megabytes to serialize."""
    return Response(_json_bytes(value), status_code=status_code, media_type="application/json", headers=headers)


def _thread_stream(public, split=False):
    """NDJSON thread snapshot: a partial line with the last messages, then the
    complete snapshot. Both lines come from one build and share one revision
    and cursor, so the client can paint the tail while the rest downloads.
    split (?stream=split): the second line is only the messages before the
    first line's, with the cursors that prove the two belong together, and
    the page joins them; the tail, most of an agent chat's bytes, comes once."""
    headers = {"Cache-Control": "no-store"}
    messages = public.get("messages") or []
    if "history_start" in public or len(messages) <= THREAD_TAIL:
        return Response(_json_line(public), media_type="application/x-ndjson", headers=headers)
    head = {**public, "messages": messages[-THREAD_TAIL:], "partial": True, "message_count": len(messages)}
    if split:
        rest = {key: public[key] for key in ("id", "revision", "event_cursor", "thread_cursor", "segments_packed") if key in public}
        rest.update(rest=True, messages=messages[:-THREAD_TAIL])
    else:
        rest = public

    first = _json_line(head)

    async def body():
        yield first
        # Serializing a multi-megabyte transcript must not stall the loop.
        yield await asyncio.to_thread(_json_line, rest)

    return StreamingResponse(body(), media_type="application/x-ndjson", headers=headers)


def _project_binding(user, thread_id: str) -> tuple[int, str, int | None] | None:
    """(host_id, cwd, project_id) of a project chat, or None for a plain chat."""
    pk = _chat_thread_pk(user, thread_id)
    # Only the binding columns matter here; a full thread view would parse the
    # whole transcript, which must stay off the event loop.
    thread = db.fetchone(
        "SELECT kind, host_id, project_id FROM chat_threads WHERE id=? AND user_id=?",
        (pk, user["id"]),
    )
    if thread is None:
        raise HTTPException(404, "Chat not found")
    if (thread["kind"] or "chat") != "project" or thread["host_id"] is None:
        return None
    host_id = int(thread["host_id"])
    cwd = ""
    if thread["project_id"] is not None:
        proj = hosts.resolve_project_id(user["id"], int(thread["project_id"]))
        if not proj or int(proj["host_id"]) != host_id:
            raise HTTPException(409, "The project binding changed. Reload before editing instructions.")
        cwd = proj.get("remote_path") or ""
    if not cwd:
        host_row = hosts.get_host(user["id"], host_id)
        cwd = (host_row or {}).get("default_cwd") or ""
    return host_id, cwd, thread["project_id"]


def _instruction_revision(binding, name, text):
    target = json.dumps([*binding, name or "AGENTS.md"], separators=(",", ":"))
    return {"binding": hashlib.sha256(target.encode()).hexdigest(),
            "version": hashlib.sha256((text or "").encode()).hexdigest()}


@router.get("/chat/threads/{thread_id}/project-agents")
async def chat_project_agents(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    binding = await asyncio.to_thread(_project_binding, user, thread_id)
    if binding is None:
        return JSONResponse({"applicable": False}, headers={"Cache-Control": "no-store"})
    # ?meta=1: what an opened chat shows without the Context sheet (the
    # notes dot); the sheet reads the body when it opens.
    return await _project_agents_payload(user, *binding, body=request.query_params.get("meta") != "1")


@router.put("/chat/threads/{thread_id}/project-agents")
async def chat_project_agents_put(request: Request, thread_id: str):
    """Write the project's instruction file from the Context sheet. Goes
    through write_file, so read-only projects, root confinement and the
    instruction cache behave as they do for the agent."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    content = raw.get("content")
    if not isinstance(content, str):
        raise HTTPException(422, "content must be a string")
    # The loader strips the body; keep the file newline-terminated.
    content = content.rstrip() + "\n" if content.strip() else ""
    binding = await asyncio.to_thread(_project_binding, user, thread_id)
    if binding is None:
        raise HTTPException(400, "Not a project chat")
    host_id, cwd, _ = binding
    from .. import workspace

    async with workspace.instruction_edit(user["id"], host_id):
        workspace.invalidate_agents_cache(user["id"], host_id)
        report = {}
        name, previous = await workspace.load_project_agents(user["id"], host_id, cwd, report=report)
        if report.get("reason") in ("host", "locked") or "\n[Project instructions truncated: " in previous:
            raise HTTPException(409, "Cannot verify the complete instruction file. Reload before saving.")
        current = _instruction_revision(binding, name, previous)
        if ("binding" in raw or "version" in raw) and any(raw.get(k) != v for k, v in current.items()):
            raise HTTPException(409, "The project or its instructions changed. Reload before saving.")
        if binding != await asyncio.to_thread(_project_binding, user, thread_id):
            raise HTTPException(409, "The project moved. Reload before saving.")
        text, rec = await workspace.execute(
            "write_file", json.dumps({"path": name or "AGENTS.md", "content": content}),
            user_id=user["id"], bound_host_id=host_id, bound_cwd=cwd,
        )
        if rec.get("status") == "error":
            raise HTTPException(400, str(rec.get("error") or text or "write failed"))
        return await _project_agents_payload(user, *binding)


async def _project_agents_payload(user, host_id: int, cwd: str, project_id: int | None, body: bool = True) -> JSONResponse:
    from .. import workspace

    report: dict = {}
    try:
        name, text = await asyncio.wait_for(
            workspace.load_project_agents(user["id"], host_id, cwd, report=report),
            timeout=4.0,
        )
    except Exception:
        report = {"reason": "host"}
        name, text = "", ""
    reason = report.get("reason") or "missing"
    payload = {
        "applicable": True,
        **_instruction_revision((host_id, cwd, project_id), name, text),
        "state": "loaded" if text else ("missing" if reason in ("missing",) else "error"),
        "name": name or None,
        "reason": reason,
        "chars": len(text or ""),
        # A cut body would overwrite the file's tail if saved back.
        "truncated": "\n[Project instructions truncated: " in (text or ""),
    }
    if body:
        payload["body"] = text or ""
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get("/chat/pool")
async def chat_pool_preview(request: Request, model: str = "", thread: str = "", refresh: bool = False):
    """The plan gauge before a reply (sources.pool_badge.preview): the pool
    account the chat's next request goes to, or null for a model outside a pool."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    model = model.strip()[:200]
    thread = thread.strip()[:80]
    if thread:
        await asyncio.to_thread(_chat_thread_pk, user, thread)
    view = await pool_badge.preview(user["id"], model, thread or None, refresh=refresh) if model else None
    return JSONResponse({"pool": view}, headers={"Cache-Control": "no-store"})



@router.post("/chat/pool/switch")
async def chat_pool_switch(request: Request):
    """Move the chat to another account of its pool (sources.pool_badge.switch)."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    form = await request.form()
    model = str(form.get("model") or "").strip()[:200]
    thread = str(form.get("thread") or "").strip()[:80]
    try:
        account = int(str(form.get("account") or "0"))
    except ValueError:
        account = 0
    if not model or account <= 0:
        return JSONResponse({"pool": None}, status_code=400)
    running = False
    if thread:
        pk = await asyncio.to_thread(_chat_thread_pk, user, thread)
        running = await asyncio.to_thread(
            db.fetchone, "SELECT 1 FROM chat_runs WHERE thread_id=? AND user_id=? AND parent_run_id IS NULL "
            "AND status IN ('queued','running') LIMIT 1", (pk, user["id"])) is not None
    view = await pool_badge.switch(user["id"], model, thread or None, account, running=running)
    return JSONResponse({"pool": view}, status_code=200 if view else 409, headers={"Cache-Control": "no-store"})


def _thread_agents(user, pk) -> dict:
    agents = chat_store.list_thread_agents(user["id"], pk)
    return {"agents": agents, "live_count": sum(1 for item in agents if item["status"] in chat_store.ACTIVE)}


def _held_jobs(request: Request) -> tuple[set, dict]:
    """What the page holds already: the finished jobs it names (done) are not
    sent again, nor a running job's output up to the characters it has
    (known, id:output_chars)."""
    done = set(request.query_params.get("done", "").split(",")[:400]) - {""}
    known = {}
    for part in request.query_params.get("known", "").split(",")[:200]:
        ident, _, chars = part.partition(":")
        if ident and chars.isdecimal() and len(chars) <= 16:
            known[ident] = int(chars)
    return done, known


def _thread_jobs(user, pk, done: set, known: dict) -> dict:
    from .. import command_jobs

    jobs = command_jobs.list_thread_jobs(user["id"], pk, known)
    by_id = {item["id"]: item for item in command_jobs.recent_terminal_jobs(user["id"], pk, done=done)}
    by_id.update((item["id"], item) for item in chat_store.historical_command_jobs(user["id"], pk, done=done))
    return {"jobs": jobs, "live_count": len(jobs), "recent": list(by_id.values())}


@router.get("/chat/threads/{thread_id}/work")
async def chat_thread_work(request: Request, thread_id: str):
    """The thread's subagents and background commands in one read (the page's
    agents strip, static/chat/agents/view.js): /agents and /jobs in one
    object, each live count under its own name. ?agents=0 leaves out the
    subagents, ?jobs=0 the commands."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    done, known = _held_jobs(request)
    with_agents = request.query_params.get("agents") != "0"
    with_jobs = request.query_params.get("jobs") != "0"

    def _load():
        # Polled while subagents or commands run: keep the database reads off
        # the event loop that also drives live streams.
        pk = _chat_thread_pk(user, thread_id)
        out = {}
        if with_jobs:
            jobs = _thread_jobs(user, pk, done, known)
            out.update(jobs=jobs["jobs"], jobs_live=jobs["live_count"], recent=jobs["recent"])
        if with_agents:
            agents = _thread_agents(user, pk)
            out.update(agents=agents["agents"], agents_live=agents["live_count"])
        return out

    return JSONResponse(await asyncio.to_thread(_load), headers={"Cache-Control": "no-store"})


# /agents and /jobs: what pages loaded before /work read. Kept for one
# release so tabs left open across the update keep their strip.
@router.get("/chat/threads/{thread_id}/agents")
async def chat_thread_agents(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    pk = await asyncio.to_thread(_chat_thread_pk, user, thread_id)
    return JSONResponse(await asyncio.to_thread(_thread_agents, user, pk), headers={"Cache-Control": "no-store"})


@router.get("/chat/threads/{thread_id}/jobs")
async def chat_thread_jobs(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    done, known = _held_jobs(request)

    def _load():
        # Polled every few seconds while the agents pane is open: keep the
        # database reads off the event loop that also drives live streams.
        return _thread_jobs(user, _chat_thread_pk(user, thread_id), done, known)

    return JSONResponse(await asyncio.to_thread(_load), headers={"Cache-Control": "no-store"})


@router.post("/chat/threads/{thread_id}/jobs/{job_id}/kill")
async def chat_thread_job_kill(request: Request, thread_id: str, job_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    pk = await asyncio.to_thread(_chat_thread_pk, user, thread_id)
    from .. import command_jobs

    # On the loop: kill cancels the job's asyncio task, which is not thread-safe.
    result = await command_jobs.kill_thread_job(user["id"], pk, str(job_id))
    if result is None:
        raise HTTPException(404, "Job not found")
    _text, trace = result
    if trace.get("status") == "error" and trace.get("error") == "not found":
        raise HTTPException(404, "Job not found")
    return JSONResponse({"ok": True, "status": trace.get("status")}, headers={"Cache-Control": "no-store"})


@router.get("/chat/threads/{thread_id}/secrets/offer")
async def chat_secret_offer(request: Request, thread_id: str):
    """Detected values a turn of this chat is waiting on, with their values:
    the owner decides which to protect (app/secret_guard.py)."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    from .. import secret_guard

    def _load():
        pk = chats.resolve_thread_pk(user["id"], thread_id)
        if pk is None:
            raise HTTPException(404, "Chat not found")
        return secret_guard.offers(user["id"]) if secret_guard.waiting(user["id"], pk) else []

    items = await asyncio.to_thread(_load)
    return JSONResponse({"pending": bool(items), "items": items}, headers={"Cache-Control": "no-store"})


@router.post("/chat/threads/{thread_id}/secrets/offer")
async def chat_secret_decide(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"chat-secrets:{user['id']}", 30, 60):
        raise HTTPException(429, "Too many decisions")
    raw = await _json_object(request)
    protect, shown = raw.get("protect", []), raw.get("shown")
    ids = [protect] if shown is None else [protect, shown]
    if (set(raw) - {"protect", "shown", "never"} or not isinstance(raw.get("never", False), bool)
            or any(not isinstance(one, list) or len(one) > 500
                   or any(not isinstance(i, int) or isinstance(i, bool) for i in one) for one in ids)):
        raise HTTPException(422, "Invalid decision")
    from .. import secret_guard

    def _decide():
        if chats.resolve_thread_pk(user["id"], thread_id) is None:
            raise HTTPException(404, "Chat not found")
        return secret_guard.decide(user["id"], protect, shown=shown, never=bool(raw.get("never")))

    done = await asyncio.to_thread(_decide)
    return JSONResponse({"ok": True, "protected": done}, headers={"Cache-Control": "no-store"})


@router.get("/chat/threads/{thread_id}/permissions")
async def chat_thread_permissions(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err

    def _load():
        pk = chats.resolve_thread_pk(user["id"], thread_id)
        if pk is None:
            raise HTTPException(404, "Chat not found")
        return permissions_mod.panel_for(user["id"], pk)

    return JSONResponse(
        await asyncio.to_thread(_load),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/chat/threads/{thread_id}/permissions/{ask_id}")
async def chat_permission_decide(request: Request, thread_id: str, ask_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"chat-perm:{user['id']}", 60, 60):
        raise HTTPException(429, "Too many permission decisions")
    raw = await _json_object(request)
    action = str(raw.get("action") or "")

    def _decide():
        pk = chats.resolve_thread_pk(user["id"], thread_id)
        if pk is None:
            raise HTTPException(404, "Chat not found")
        try:
            if action == "extend":
                return permissions_mod.extend(user["id"], pk, ask_id)
            return permissions_mod.resolve(user["id"], pk, ask_id, action)
        except ValueError:
            raise HTTPException(422, "Invalid action") from None
        except LookupError:
            raise HTTPException(404, "Permission request not found") from None

    payload = await asyncio.to_thread(_decide)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.delete("/chat/permissions/grants/{grant_id}")
async def chat_permission_grant_delete(request: Request, grant_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    try:
        gid = int(grant_id)
    except ValueError:
        raise HTTPException(404, "Grant not found") from None
    if not await asyncio.to_thread(permissions_mod.revoke_grant, user["id"], gid):
        raise HTTPException(404, "Grant not found")
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


@router.patch("/chat/threads/{thread_id}")
async def chat_thread_patch(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    if "history" in raw:
        if set(raw) - {"history", "expected_revision", "command_id"} or not isinstance(raw["history"], dict):
            raise HTTPException(422, "Invalid history command")
        try:
            thread = await asyncio.to_thread(chats.update_thread, user["id"], thread_id, history=raw["history"],
                                             window=_history_window(request), expected_revision=_chat_revision(raw),
                                             command_id=_chat_command(raw))
        except chats.ChatValidationError as exc:
            raise _chat_validation_error(exc) from None
        if not thread:
            raise HTTPException(404, "Chat not found")
        return await asyncio.to_thread(_public_thread_json, thread, user, pack=True)
    if set(raw) - {"title", "model", "archived", "pinned", "messages", "context", "tools", "expected_revision", "command_id", "bypass_permissions", "auto_permissions", "reasoning_effort", "memory_off"}:
        raise HTTPException(422, "Unsupported chat fields")
    kwargs = {"expected_revision": _chat_revision(raw), "command_id": raw.get("command_id")}
    if "memory_off" in raw:
        if not isinstance(raw["memory_off"], bool):
            raise HTTPException(422, "memory_off must be true or false")
        kwargs["memory_off"] = raw["memory_off"]
    if "bypass_permissions" in raw:
        if not isinstance(raw["bypass_permissions"], bool):
            raise HTTPException(422, "bypass_permissions must be true or false")
        kwargs["bypass_permissions"] = raw["bypass_permissions"]
    if "auto_permissions" in raw:
        if not isinstance(raw["auto_permissions"], bool):
            raise HTTPException(422, "auto_permissions must be true or false")
        kwargs["auto_permissions"] = raw["auto_permissions"]
    if "title" in raw:
        if not isinstance(raw["title"], str):
            raise HTTPException(400, "Invalid title")
        kwargs["title"] = raw["title"]
    if "model" in raw:
        if not isinstance(raw["model"], str):
            raise HTTPException(400, "Invalid model")
        kwargs["model"] = raw["model"]
    if "archived" in raw:
        if not isinstance(raw["archived"], bool):
            raise HTTPException(422, "archived must be true or false")
        kwargs["archived"] = raw["archived"]
    if "pinned" in raw:
        if not isinstance(raw["pinned"], bool):
            raise HTTPException(422, "pinned must be true or false")
        kwargs["pinned"] = raw["pinned"]
    if "messages" in raw:
        if not isinstance(raw["messages"], list):
            raise HTTPException(400, "Invalid messages")
        kwargs["messages"] = raw["messages"]
    if "context" in raw:
        if not isinstance(raw["context"], str):
            raise HTTPException(400, "Invalid context")
        kwargs["context"] = raw["context"]
    if "tools" in raw:
        kwargs["tools"] = raw["tools"]
    if "reasoning_effort" in raw:
        if not isinstance(raw["reasoning_effort"], str):
            raise HTTPException(400, "Invalid reasoning_effort")
        kwargs["reasoning_effort"] = raw["reasoning_effort"]
    # ?brief=1: the page reads only the revision and the list row, so a
    # transcript save answers without the transcript, as a settings save does.
    kwargs["brief"] = request.query_params.get("brief") == "1"
    try:
        thread = await asyncio.to_thread(chats.update_thread, user["id"], thread_id, **kwargs)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    if not thread:
        raise HTTPException(404, "Chat not found")
    if "auto_permissions" in kwargs:
        logger.info(
            "auto_permissions user=%s thread=%s wanted=%s stored=%s",
            user["id"], thread_id, kwargs["auto_permissions"], thread.get("auto_permissions"),
        )
    # Packed like the snapshot (?pack=1) when the save sent a transcript.
    return await asyncio.to_thread(_public_thread_json, thread, user, pack=request.query_params.get("pack") == "1")


@router.post("/chat/threads/{thread_id}/title")
async def chat_thread_title_regen(request: Request, thread_id: str):
    """Regenerate the chat title from the whole conversation.

    Runs in the background as a standalone upstream request; the thread's
    messages are untouched so the conversation's prompt cache stays valid.
    """
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    def _load():
        # Parsing a multi-megabyte transcript is the cost here: keep it off
        # the event loop.
        pk = chats.resolve_thread_pk(user["id"], thread_id)
        if pk is None:
            return None
        row = db.fetchone("SELECT messages,title_job_until FROM chat_threads WHERE id=? AND user_id=?", (pk, user["id"]))
        if row is None:
            return None
        try:
            messages = chats.parse_messages(row["messages"])
        except Exception:
            messages = []
        return pk, row, chats.first_user_text(messages).strip()

    loaded = await asyncio.to_thread(_load)
    if loaded is None:
        raise HTTPException(404, "Chat not found")
    pk, row, first_user_text = loaded
    if not first_user_text:
        raise HTTPException(400, "Nothing to title yet")
    if row["title_job_until"] and row["title_job_until"] > db.now():
        return JSONResponse({"started": False, "busy": True}, headers={"Cache-Control": "no-store"})
    if not limiter.allow(f"chat-title-thread:{user['id']}:{pk}", settings.chat_title_per_thread_per_hour, 3600):
        raise HTTPException(429, "Title regeneration limit reached for this chat")
    if not limiter.allow(f"chat-title-user:{user['id']}", settings.chat_title_per_user_per_hour, 3600):
        raise HTTPException(429, "Title regeneration limit reached for your account")
    chat_titles.spawn_regen(user["id"], pk)
    return JSONResponse({"started": True}, headers={"Cache-Control": "no-store"})


@router.post("/chat/threads/{thread_id}/recap")
async def chat_thread_recap(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    pk = await asyncio.to_thread(_chat_thread_pk, user, thread_id)
    if not limiter.allow(f"chat-recap:{user['id']}", 20, 3600):
        raise HTTPException(429, "Recap request limit reached")
    try:
        await asyncio.to_thread(chat_recaps.request_manual, user["id"], pk)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    return JSONResponse({"started": True}, headers={"Cache-Control": "no-store"})


@router.delete("/chat/threads/{thread_id}")
async def chat_thread_delete(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    revision = _chat_revision(raw)

    def _delete():
        from .. import chat_views

        if chats.delete_thread(user["id"], thread_id, expected_revision=revision, command_id=raw.get("command_id")):
            return True, None
        pk = chats.resolve_thread_pk(user["id"], thread_id)
        return False, chat_views.thread_revision(user["id"], pk) if pk is not None else None

    try:
        deleted, current = await asyncio.to_thread(_delete)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    if deleted:
        return JSONResponse({"ok": True})
    if current is None:
        raise HTTPException(404, "Chat not found")
    # The current revision lets the client retry without downloading the chat.
    return JSONResponse({"detail": "Chat changed; retry with the current revision", "revision": current}, status_code=409)


@router.post("/chat/threads/{thread_id}/compact")
async def chat_compact(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"api-user:{user['id']}", settings.api_rate_per_minute, 60):
        raise HTTPException(429, "Too many requests")
    raw = await _json_object(request)
    if set(raw) - {"expected_revision", "command_id", "instructions", "strategy", "run_id"}:
        raise HTTPException(422, "Unsupported compact fields")
    defer = request.headers.get("prefer") == "respond-async"
    run_id = raw.get("run_id")
    if run_id is not None and (not isinstance(run_id, str) or not run_id or len(run_id) > 128):
        raise HTTPException(400, "Invalid run id")
    instructions = raw.get("instructions") or ""
    if instructions is None:
        instructions = ""
    if not isinstance(instructions, str) or len(instructions) > 2000:
        raise HTTPException(400, "Invalid instructions")
    strategy = raw.get("strategy")
    if strategy is not None and (not isinstance(strategy, str) or strategy not in ctxmod.STRATEGIES):
        raise HTTPException(400, "Invalid strategy")

    command = _chat_command(raw)

    def _prepare():
        pk = _chat_thread_pk(user, thread_id)
        revision = _chat_revision(raw)
        try:
            prepared = chat_store.prepare_compact(
                user["id"], pk, revision, command, defer=defer, run_id=run_id,
            )
        except chats.ChatValidationError as exc:
            raise _chat_validation_error(exc) from None
        if prepared.get("queued"):
            return pk, revision, prepared, _json(prepared, 202)
        if prepared.get("idempotent"):
            return pk, revision, prepared, _json(
                {
                    "thread": _chat_public_thread(prepared["thread"], user, pk=pk),
                    "compacted": prepared.get("compacted", True),
                    "idempotent": True,
                },
                headers={"Cache-Control": "no-store"},
            )
        return pk, revision, prepared, None

    pk, revision, prepared, reply = await asyncio.to_thread(_prepare)
    if reply is not None:
        return reply
    key = (user["id"], pk)
    if chat_runtime.compacting(*key):
        return _json({"compacting": True}, 202)
    if defer:
        # Do not hold the HTTP connection open for a whole model generation.
        # The chat's existing events carry the outcome, even after reconnect.
        root = prepared["run_id"]

        async def standalone(job):
            # A root that ended without another tool has already receipted
            # the command. Read its final revision and guard the save with it.
            cmd = None if root else command
            ready = await asyncio.to_thread(chat_store.prepare_compact, *key, None if root else revision, cmd)
            if job.result.done():
                return job.result.result()
            if ready.get("idempotent"):
                return {}
            return await _write_compact(request, user, cmd, pk, ready["thread"]["revision"], ready,
                                        instructions, strategy, job=job)

        chat_runtime.ManualCompaction(key, root, instructions, strategy, standalone)
        return _json({"queued": True} if root else {"compacting": True}, 202)
    with chat_runtime.hold_wakes(*key):
        return await _write_compact(request, user, command, pk, revision, prepared, instructions, strategy)


async def _write_compact(request: Request, user, command, pk: int, revision, prepared: dict, instructions: str, strategy, *, job=None):
    """The summary and its save, once chat_compact has admitted it."""
    thread = prepared["thread"]
    messages = prepared["history"]
    prompt_snapshot = (prepared.get("history_info") or {}).pop("prompt_snapshot", None)

    def _not_compacted(reason):
        try:
            chat_store.remember_compact(user["id"], command, prepared["fingerprint"], thread, compacted=False)
        except chats.ChatValidationError as exc:
            raise _chat_validation_error(exc) from None
        if job:
            return {"reason": reason}
        return _json(
            {"thread": _chat_public_thread(thread, user, pk=pk), "compacted": False, "reason": reason},
            headers={"Cache-Control": "no-store"},
        )

    if not ctxmod.compactable_transcript(messages, keep_tail=(thread.get("compaction") or {}).get("keep_tail"), provider=True):
        return await asyncio.to_thread(_not_compacted, "not_enough")

    limit = ((thread.get("compaction") or {}).get("meter") or {}).get("limit")

    if prompt_snapshot and isinstance(prompt_snapshot.get("system"), str):
        from .. import chat_prompts as prompts_mod, memory as memory_mod

        snap_ctx = prompt_snapshot.get("context") if isinstance(prompt_snapshot.get("context"), dict) else {}
        frozen_mem = snap_ctx.get("memory_mode") if "memory_mode" in snap_ctx else ("confirm" if "Memory index:" in prompt_snapshot["system"] else "off")
        live_mem = await asyncio.to_thread(memory_mod.effective_mode, user["id"], pk, frozen=frozen_mem)
        snap_proj = snap_ctx.get("memory_project") if "memory_project" in snap_ctx else thread.get("project_id")
        if (live_mem == "off"
                or memory_mod.mode_rank(live_mem) < memory_mod.mode_rank(frozen_mem)
                or snap_proj != thread.get("project_id")):
            prompt_snapshot = dict(prompt_snapshot)
            prompt_snapshot["system"] = prompts_mod.strip_memory_section(prompt_snapshot["system"])
            if isinstance(prompt_snapshot.get("tools"), list):
                allowed_mem = {s["function"]["name"] for s in memory_mod.tool_schemas(live_mem)}
                prompt_snapshot["tools"] = [
                    s for s in prompt_snapshot["tools"]
                    if (s.get("function") or {}).get("name") not in chat_tools.MEMORY_TOOL_IDS
                    or (s.get("function") or {}).get("name") in allowed_mem
                ]

    async def _sum(head, instructions=""):
        rows = [{"role": "system", "content": prompt_snapshot["system"]}, *head] if prompt_snapshot else head
        return await chat_runtime.summarize_conversation(
            request, user, thread.get("model") or "", rows, instructions, limit=limit,
            tools=prompt_snapshot.get("tools") if prompt_snapshot else None,
            cache_key=f"thread:{pk}",
        )

    try:
        checkpoint = await chat_runtime.cancellable_compaction((user["id"], pk), ctxmod.build_checkpoint(
            messages,
            strategy=strategy,
            instructions=instructions.strip(),
            trigger="manual",
            summarize=_sum,
            tokens_before=((thread.get("compaction") or {}).get("meter") or {}).get("used") or 0,
            keep_tail=(thread.get("compaction") or {}).get("keep_tail"),
            provider=True,
        ))
    except chat_runtime.CompactionCancelled:
        return await asyncio.to_thread(_not_compacted, "cancelled")
    if checkpoint and ctxmod.summary_fell_back(strategy, checkpoint.get("strategy")):
        # A manual compact asked for a summary; silently keeping a clipped
        # handoff instead would lose detail the user never agreed to drop.
        raise HTTPException(502, chat_runtime.SUMMARY_FAILED)
    if not checkpoint:
        return await asyncio.to_thread(_not_compacted, "not_enough")
    checkpoint["summary"] = (checkpoint.get("summary") or "").rstrip() + await asyncio.to_thread(
        chat_runtime.handoff_state, user["id"], pk, ctxmod.loaded_skills(messages))

    def _finish():
        try:
            view = chat_store.finish_compact(
                user["id"],
                pk,
                checkpoint,
                command_id=command,
                fingerprint=prepared["fingerprint"],
                expected_revision=revision,
                replay=messages,
                history_info=prepared.get("history_info"),
            )
        except chats.ChatValidationError as exc:
            raise _chat_validation_error(exc) from None
        if job:
            return {}
        return _json(
            {"thread": _chat_public_thread(view, user, pk=pk), "compacted": True},
            headers={"Cache-Control": "no-store"},
        )

    if job:
        if job.result.done():
            return job.result.result()
        job.saving = True
    return await asyncio.to_thread(_finish)


@router.post("/chat/threads/{thread_id}/compact/cancel")
async def chat_compact_cancel(request: Request, thread_id: str):
    """Stop the chat's compaction in flight: a manual one, or an auto-compact
    in its running reply (which then goes on without compacting)."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    pk = await asyncio.to_thread(_chat_thread_pk, user, thread_id)
    return _json({"cancelled": chat_runtime.cancel_compaction(user["id"], pk)}, headers={"Cache-Control": "no-store"})


@router.post("/chat/threads/{thread_id}/compact/undo")
async def chat_compact_undo(request: Request, thread_id: str):
    """Drop the latest compaction: the chat shows and replays the turns its
    handoff replaced again."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    if set(raw) - {"expected_revision"}:
        raise HTTPException(422, "Unsupported fields")

    def _undo():
        pk = _chat_thread_pk(user, thread_id)
        try:
            view = chat_store.undo_compact(user["id"], pk, _chat_revision(raw))
        except chats.ChatValidationError as exc:
            raise _chat_validation_error(exc) from None
        return _json({"thread": _chat_public_thread(view, user, pk=pk)}, headers={"Cache-Control": "no-store"})

    return await asyncio.to_thread(_undo)


@router.post("/chat/threads/{thread_id}/compaction")
async def chat_compaction_settings(request: Request, thread_id: str):
    """The chat's own auto-compact choice. auto: true, false or null (the
    server's setting); at: the share of the window it runs at, or null."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    if set(raw) - {"auto", "at"}:
        raise HTTPException(422, "Unsupported compaction fields")
    auto, at = raw.get("auto"), raw.get("at")
    if auto is not None and not isinstance(auto, bool):
        raise HTTPException(400, "Invalid auto")
    if at is not None and ctxmod.auto_compact_at(at) is None:
        raise HTTPException(400, f"at must be between {ctxmod.AUTO_AT_MIN} and {ctxmod.AUTO_AT_MAX}")
    saved = await asyncio.to_thread(chat_store.save_auto_compact, user["id"], thread_id, auto=auto, at=at)
    if saved is None:
        raise HTTPException(404, "Chat not found")
    return _json({"auto_compact": saved[0], "auto_compact_at": saved[1]}, headers={"Cache-Control": "no-store"})


@router.post("/chat/threads/{thread_id}/fork")
async def chat_thread_fork(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"api-user:{user['id']}", settings.api_rate_per_minute, 60):
        raise HTTPException(429, "Too many requests")
    raw = await _json_object(request)
    try:
        thread = await asyncio.to_thread(
            chats.fork_thread, user["id"], thread_id, expected_revision=_chat_revision(raw), command_id=_chat_command(raw)
        )
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    if not thread:
        raise HTTPException(404, "Chat not found")
    return await asyncio.to_thread(_public_thread_json, thread, None, 201)


@router.post("/chat/threads/{thread_id}/project")
async def chat_thread_move_project(request: Request, thread_id: str):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    # Both ids null moves the session back to the plain chats.
    if "host_id" not in raw or "project_id" not in raw:
        raise HTTPException(422, "host_id and project_id are required")
    revision, command = _chat_revision(raw), _chat_command(raw)
    try:
        thread = await asyncio.to_thread(
            chats.move_thread_to_project, user["id"], thread_id, raw["host_id"], raw["project_id"],
            expected_revision=revision, command_id=command,
        )
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    if not thread:
        raise HTTPException(404, "Chat not found")
    return await asyncio.to_thread(_public_thread_json, thread)


@router.get("/chat/context")
async def chat_context_get(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    thread_id = request.query_params.get("thread_id")

    def _load():
        data = chats.get_user_context(user["id"])
        thread_context = ""
        tools = list(chat_tools.DEFAULT_TOOLS)
        thread_memory_off = None
        if thread_id:
            # get_thread builds the full view (transcript parse + meter); keep it
            # off the event loop.
            thread = chats.get_thread(user["id"], thread_id)
            if thread:
                thread_context = thread.get("context") or ""
                if "tools" in thread and thread["tools"] is not None:
                    tools = thread["tools"]
                thread_memory_off = bool(thread.get("memory_off"))
        return data, thread_context, tools, thread_memory_off

    data, thread_context, tools, thread_memory_off = await asyncio.to_thread(_load)
    return JSONResponse(
        {
            **data,
            "thread_context": thread_context,
            **({"memory_off": thread_memory_off} if thread_memory_off is not None else {}),
            "tools": tools,
            "limits": {"context": chats.CONTEXT_MAX},
        },
        headers={"Cache-Control": "no-store"},
    )


@router.put("/chat/context")
async def chat_context_put(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    if set(raw) - {"instructions", "profile", "recaps", "artifacts", "memory", "memory_mode", "pick_model", "code_mode", "suggestions", "compact_at", "expected_revision", "command_id"}:
        raise HTTPException(422, "Unsupported context fields")
    kwargs = {"expected_revision": _chat_revision(raw), "command_id": raw.get("command_id")}
    if "instructions" in raw:
        if not isinstance(raw["instructions"], str):
            raise HTTPException(400, "Invalid instructions")
        kwargs["instructions"] = raw["instructions"]
    if "profile" in raw:
        if not isinstance(raw["profile"], str):
            raise HTTPException(400, "Invalid profile")
        kwargs["profile"] = raw["profile"]
    if "recaps" in raw:
        if not isinstance(raw["recaps"], bool):
            raise HTTPException(400, "Invalid recaps")
        kwargs["recaps"] = raw["recaps"]
    if "artifacts" in raw:
        if not isinstance(raw["artifacts"], bool):
            raise HTTPException(400, "Invalid artifacts")
        kwargs["artifacts"] = raw["artifacts"]
    if "memory" in raw:
        if not isinstance(raw["memory"], bool):
            raise HTTPException(400, "Invalid memory")
        kwargs["memory"] = raw["memory"]
    if "memory_mode" in raw:
        from .. import memory as memory_mod

        if raw["memory_mode"] not in memory_mod.MODES:
            raise HTTPException(400, "Invalid memory_mode")
        kwargs["memory_mode"] = raw["memory_mode"]
    if "pick_model" in raw:
        if not isinstance(raw["pick_model"], bool):
            raise HTTPException(400, "Invalid pick_model")
        kwargs["pick_model"] = raw["pick_model"]
    if "suggestions" in raw:
        if not isinstance(raw["suggestions"], bool):
            raise HTTPException(400, "Invalid suggestions")
        kwargs["suggestions"] = raw["suggestions"]
    if "code_mode" in raw:
        if raw["code_mode"] not in chat_tools.CODE_MODES:
            raise HTTPException(400, "Invalid code_mode")
        kwargs["code_mode"] = raw["code_mode"]
    if "compact_at" in raw:
        if raw["compact_at"] is not None and ctxmod.account_compact_at(raw["compact_at"]) is None:
            raise HTTPException(400, "compact_at must be 0, 50 to 95, or null")
        kwargs["compact_at"] = raw["compact_at"]

    def _save():
        return chats.set_user_context(user["id"], **kwargs, strict=True) if kwargs else chats.get_user_context(user["id"])

    try:
        data = await asyncio.to_thread(_save)
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    return JSONResponse(data)


@router.put("/chat/drafts")
async def chat_draft_put(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"chat-draft:{user['id']}", 240, 60):
        raise HTTPException(429, "Too many draft saves")
    raw = await _json_object(request)
    if set(raw) - {"key", "text", "origin", "if_empty"}:
        raise HTTPException(422, "Unsupported draft fields")
    if not isinstance(raw.get("if_empty", False), bool):
        raise HTTPException(422, "if_empty must be a boolean")
    try:
        await asyncio.to_thread(chat_drafts.set_draft, user["id"], raw.get("key"), raw.get("text"), raw.get("origin"),
                                if_empty=raw.get("if_empty", False))
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    return Response(status_code=204)


@router.put("/chat/favorites")
async def chat_favorite_put(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    if set(raw) - {"model", "on"}:
        raise HTTPException(422, "Unsupported favorite fields")
    try:
        ids = await asyncio.to_thread(model_favorites.set_favorite, user["id"], raw.get("model"), raw.get("on"))
    except chats.ChatValidationError as exc:
        raise _chat_validation_error(exc) from None
    return JSONResponse({"models": ids})


@router.post("/chat/notices/{notice_id}/dismiss")
async def chat_notice_dismiss(request: Request, notice_id: int):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    await asyncio.to_thread(notices.dismiss, user["id"], notice_id)
    return JSONResponse({"ok": True})


@router.post("/chat/completions")
async def chat_web_completions(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    # Old open pages must not retain a second, browser-owned transcript writer.
    raise HTTPException(409, "Chat has been upgraded. Refresh this page to use synchronized conversations.")
