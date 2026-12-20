"""What the assistant does in the user's other chats, as the user, and the
signed proposals the user confirms (docs/assistant.md › Cards).

check() validates an action and finds the level for its target (the target's
project override, else the account's); execute() does it through the same
functions the chat page uses. At level suggest, or after the turn read another
chat, the tools hand back propose()'s card instead, and POST /assistant/actions
(confirm) verifies the card's signature, checks the level and the target again,
and executes it once.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from uuid import uuid4

from . import assistant, assistant_brain, assistant_decisions, assistant_management, chat_threads, chat_tx, db, hosts
from .assistant_management import ActionError
from .config import settings as app_settings

logger = logging.getLogger(__name__)

ACTIONS = ("send_to_chat", "start_chat", "stop_run", "resume_run", "answer_ask", "dismiss_item", "send_to_agent",
           "follow_chat", "watch", "stop_watch", *assistant_management.ACTIONS)
DELIVERIES = ("await", "background", "detached")
MODES = ("queue", "steer")
DECISIONS = ("allow", "deny")
TEXT_MAX = 8000
SUMMARY_QUOTE = 80
_LEDGER = "assistant-action:"
# A card expires well inside the ledger's retention (chat_tx.COMMAND_RECEIPT_DAYS),
# so an id whose receipt was pruned can never run again.
PROPOSAL_TTL_S = 7 * 86400


def origin_line(name: str) -> str:
    """The server-added first line of every message the assistant sends."""
    return f"From {name}, your assistant:"


def _quote(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= SUMMARY_QUOTE else text[:SUMMARY_QUOTE - 1] + "\u2026"


def _chat_project(uid, thread, conn=None):
    if thread["archived"]:
        raise ActionError("that chat is archived")
    pid = thread["project_id"]
    project = assistant_management.project(uid, pid, conn=conn, start=True, include_path=True) if pid is not None else None
    if (thread["kind"] != ("project" if project else "chat")
            or thread["host_id"] != (project["host_id"] if project else None)):
        raise ActionError("chat binding changed or unavailable; find the chat again")
    return project


def _destination(uid, project, chat=""):
    from . import secret_guard
    from .push import _redact_secrets

    masks = secret_guard.map_for(uid)
    if masks.broken:
        raise ActionError("cannot safely display this destination")
    project = project or {}
    fields = {"project": project.get("name"), "host": project.get("alias"), "path": project.get("remote_path"), "chat": chat}
    return {key: _redact_secrets(secret_guard.mask_text(masks, value or "")) for key, value in fields.items()}


def _send_label(destination):
    label = f"“{destination['chat']}”"
    if destination["project"]:
        label += f" in project {destination['project']} on {destination['host']}"
    return label


def _target(user_id: int, chat, *, route=False) -> dict:
    """One of the user's chats by public id; never the assistant's own."""
    if not isinstance(chat, str) or not chat.strip() or len(chat) > 64:
        raise ActionError("chat must be a chat's public id (from list_work or find_chat)")
    row = db.fetchone(
        """SELECT t.id, t.public_id, t.title, t.project_id, t.host_id, t.kind, t.revision, t.archived FROM chat_threads t
           WHERE t.user_id=? AND t.public_id=?""", (int(user_id), chat.strip()))
    if row is None or row["kind"] == chat_threads.ASSISTANT_KIND:
        raise ActionError(f"no chat {chat.strip()!r}; find it with find_chat or list_work")
    return {"id": int(row["id"]), "public_id": row["public_id"], "title": row["title"] or "New chat",
            "revision": int(row["revision"]), "archived": bool(row["archived"]),
            "project_id": int(row["project_id"]) if row["project_id"] is not None else None,
            **({"project": _chat_project(user_id, row)} if route else {})}


def _text(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ActionError("text is required")
    if len(value) > TEXT_MAX:
        raise ActionError(f"text is {len(value)} characters; the limit is {TEXT_MAX}")
    return value.strip()


def _ask_row(user_id: int, ask_id):
    if not isinstance(ask_id, str) or not ask_id.strip():
        raise ActionError("ask_id is required (the ref of an ask on the board)")
    return db.fetchone(
        """SELECT id, thread_id, run_id, status, kind, secret, user_only, tool, command, host_id, path, cwd, expires_at
           FROM chat_permission_asks
           WHERE id=? AND user_id=?""", (ask_id.strip(), int(user_id)))


def _target_run(user_id, thread_id, action):
    from . import chat_run_state

    root = chat_run_state.thread_root_run(user_id, thread_id, include_request=False)
    if action == "steer" and root and root.get("stopped_at"):
        return None
    eligible = chat_tx.ACTIVE if action in ("stop_run", "steer") else ("interrupted", "cancelled")
    return root["id"] if root and root["status"] in eligible else None


def _delivery(args, out):
    if "delivery" in args:
        if args["delivery"] not in DELIVERIES:
            raise ActionError("delivery must be await, background or detached")
        out["delivery"] = args["delivery"]


def delegates(action, args):
    return action in ("send_to_chat", "start_chat", "follow_chat") or (action == "create_project" and "text" in args)


def delegations(uid, settings=None):
    from . import assistant_delivery, assistant_watches

    if settings is None:
        row = db.fetchone("SELECT settings FROM assistant_profiles WHERE user_id=? AND thread_id IS NOT NULL", (uid,))
        if not row:
            return []
        settings = assistant._settings(row["settings"])
    if not assistant_brain.reaches(assistant_brain.top_level(settings), "read"):
        return []
    cards = assistant_delivery.items(uid, settings) + assistant_watches.items(uid, settings)
    return sorted(cards, key=lambda item: item.get("at") or "", reverse=True)


def check(user_id: int, settings: dict, action: str, args) -> dict:
    """{args, level, summary, where} for one action, or ActionError. args comes
    back normalized: what a proposal signs and execute() takes."""
    from . import permissions

    if action not in ACTIONS:
        raise ActionError("unknown action")
    if not isinstance(args, dict):
        raise ActionError("args must be an object")
    if action in ("watch", "stop_watch"):
        from . import assistant_watches

        if not assistant_brain.reaches(settings["level"], "suggest"):
            raise ActionError("watches need account reach suggest or act")
        if action == "watch":
            return assistant_watches.check(user_id, settings, args)
        token = args.get("schedule")
        for item in assistant_watches.items(user_id, settings):
            if token and item.get("schedule") == token and item.get("enabled"):
                return {"args": {"schedule": token, "name": item["title"], "id": item["id"]}, "level": "suggest",
                        "summary": f"Stop watching “{item['title']}”. This disables future checks."}
        raise ActionError("no matching active assistant watch")
    if action == "dismiss_item":
        return assistant_decisions.check(user_id, settings, args)
    if action == "send_to_agent":
        from . import assistant_agents

        return assistant_agents.check_send(user_id, settings, args)
    if action in assistant_management.ACTIONS:
        try:
            return assistant_management.check(user_id, settings, action, args)
        except hosts.HostError as exc:
            raise ActionError(exc.detail) from None
    if action == "start_chat":
        text = _text(args.get("text"))
        project = args.get("project")
        out = {"text": text}
        _delivery(args, out)
        where, project_id = "chats outside projects", None
        row = (assistant_management.project(user_id, project, start=True, include_path=True)
               if project not in (None, "") else None)
        destination = out["destination"] = _destination(user_id, row)
        if row:
            project_id, where = int(row["id"]), f"project {destination['project']} on {destination['host']}"
            out.update(project=str(project_id), target=row["target"])
        summary = f"Start a new chat{' in ' + where if project_id else ''}: \u201c{_quote(text)}\u201d"
    elif action == "answer_ask":
        if not settings["features"].get("answer_asks"):
            raise ActionError("answering permission asks is off in the assistant's settings")
        decision = args.get("decision")
        if decision not in DECISIONS:
            raise ActionError("decision must be allow or deny")
        row = _ask_row(user_id, args.get("ask_id"))
        if row is None or row["status"] != "pending" or permissions.ask_expired(row["expires_at"]):
            raise ActionError("that permission ask is no longer pending")
        if permissions.user_only(row) or row["kind"] not in ("path", "shell"):
            raise ActionError("only the user can answer this ask: it involves a protected action, secret or blocked command")
        thread = db.fetchone("SELECT public_id, title, project_id, kind FROM chat_threads WHERE id=? AND user_id=?",
                             (row["thread_id"], int(user_id)))
        if thread is None or thread["kind"] == chat_threads.ASSISTANT_KIND:
            raise ActionError("that permission ask is no longer pending")
        project_id = thread["project_id"]
        where = f"\u201c{thread['title'] or 'New chat'}\u201d"
        out = {"ask_id": row["id"], "decision": decision, "target": assistant_management._stamp(row),
               "request": row["command"] or row["path"] or row["tool"], "cwd": row["cwd"], "machine": row["host_id"]}
        if project_id is not None:
            out["project"] = str(project_id)
        what = _quote(row["command"] or row["path"] or row["tool"])
        summary = f"{'Allow once' if decision == 'allow' else 'Deny'}: {what} in {where}"
    else:
        target = _target(user_id, args.get("chat"), route=action in ("send_to_chat", "follow_chat"))
        project_id, where = target["project_id"], f"\u201c{target['title']}\u201d"
        out = {"chat": target["public_id"]}
        if project_id is not None:
            out["project"] = str(project_id)
        if action == "follow_chat":
            if not assistant_brain.reaches(assistant_brain.level_for(settings, project_id), "read"):
                raise ActionError("following this chat requires read access")
            run_id = _target_run(user_id, target["id"], "stop_run")
            if not run_id:
                raise ActionError("no active turn to follow; read the chat for its last reply")
            out["run_id"] = run_id
            _delivery(args, out)
            if out.get("delivery") == "detached":
                raise ActionError("follow_chat requires await or background delivery")
            return {"args": out, "level": assistant_brain.level_for(settings, project_id),
                    "summary": f"Return the running turn’s answer from {where} here."}
        if action == "send_to_chat":
            if "project" in args:
                intended = args["project"]
                intended = None if intended in (None, "", "standalone") else assistant_management._id(intended, "project")
                if intended != project_id:
                    raise ActionError("chat does not match the intended project; find the chat in the right project")
            _delivery(args, out)
            destination = _destination(user_id, target["project"], target["title"])
            where = _send_label(destination)
            if project_id is not None:
                out["target"] = target["project"]["target"]
            elif "project" in args:
                out["project"] = ""
            # Keep the legacy bare-chat wire shape only when no project was specified or resolved.
            if "project" in out:
                out["destination"] = destination
            mode = args.get("mode") or "queue"
            if mode not in MODES:
                raise ActionError("mode must be queue or steer")
            if mode == "steer":
                out["run_id"] = _target_run(user_id, target["id"], "steer")
                if not out["run_id"]:
                    raise ActionError("no active turn to steer; use queue for a new turn")
            out.update(text=_text(args.get("text")), mode=mode)
            summary = f"Send to {where}: \u201c{_quote(out['text'])}\u201d"
        else:
            if run_id := _target_run(user_id, target["id"], action):
                out["run_id"] = run_id
            summary = f"Stop the run in {where}" if action == "stop_run" else f"Resume the interrupted run in {where}"
    level = assistant_brain.level_for(settings, project_id)
    if not assistant_brain.reaches(level, "suggest"):
        if level == "off":
            where = "this destination"
        raise ActionError(f"the assistant's reach for {where} is {level}; this needs suggest or act")
    return {"args": out, "level": level, "summary": summary if summary.endswith("\u201d") else summary + "."}


async def _owner(user_id: int) -> dict:
    from . import accounts

    owner = await asyncio.to_thread(accounts.get_user, user_id)
    if owner is None:
        raise ActionError("account not found")
    return dict(owner)


async def _queue(user_id: int, target: dict, body: str, item_id: str) -> str:
    from . import chat_runs

    sent, held = await chat_runs.queue_message(user_id, target["id"], {"id": item_id, "text": body, "_assistant": True})
    if sent:
        return f"Sent to {target['title']} [{target['public_id']}]; its turn started."
    if held:
        return f"Queued in {target['title']} [{target['public_id']}], but its queue is on hold until the user sends it."
    return f"Queued in {target['title']} [{target['public_id']}]; it starts when the current turn ends."


def _recheck(uid, action, args, confirmed=True):
    settings = assistant.profile(uid)["settings"]
    current = check(uid, settings, action, args)
    if not confirmed and current["level"] != "act":
        raise ActionError("this action requires confirmation")
    if action in ("start_chat", "send_to_chat") and "destination" not in args:
        # Older cards still bind the public id and project endpoint, but have no display fields.
        current["args"].pop("destination", None)
    if current["args"] != args:
        if action in ("stop_run", "resume_run") or args.get("mode") == "steer":
            raise ActionError("the run changed; ask again")
        raise ActionError("the target changed; ask again")
    return settings


async def execute(user_id: int, action: str, args: dict, *, proposal_id: str = "") -> str:
    """Model-facing execution never authorizes management operations."""
    if action in (*assistant_management.ACTIONS, "watch", "stop_watch"):
        raise ActionError("this action requires confirmation")
    if action == "send_to_chat" and not proposal_id:
        # Legacy direct calls need the same durable queue binding as workspace calls.
        proposal_id = uuid4().hex
    if not proposal_id:
        return await _execute(user_id, action, args, proposal_id="")
    if not await asyncio.to_thread(_claim, user_id, proposal_id, action=action, args=args):
        raise ActionError("this turn already requested that change; check its status instead of repeating it")
    try:
        result = await _execute(user_id, action, args, proposal_id=proposal_id)
    except ActionError:
        await asyncio.to_thread(_unclaim, user_id, proposal_id)
        raise
    await asyncio.to_thread(_finish, user_id, proposal_id, result)
    return result


async def _execute(user_id: int, action: str, args: dict, *, proposal_id: str, confirmed: bool = False) -> str:
    from . import chat_queue, chat_recovery, chat_run_state, chat_runs, chats, permissions

    uid = int(user_id)
    item_id = "as-" + (proposal_id or uuid4().hex)
    turn_id = chat_queue.command_id(item_id)
    try:
        if action == "follow_chat":
            await asyncio.to_thread(_recheck, uid, action, args, confirmed)
            return f"Following the running turn [{args['chat']}]."
        if action in ("watch", "stop_watch"):
            from . import assistant_watches, schedules

            await asyncio.to_thread(_recheck, uid, action, args, confirmed)
            if action == "watch":
                return await asyncio.to_thread(assistant_watches.apply, uid, args, proposal_id)
            try:
                await asyncio.to_thread(schedules.patch_schedule, uid, args["schedule"], {"enabled": False})
            except schedules.ScheduleError as exc:
                raise ActionError(exc.detail) from None
            return "Stopped watching."
        if action in ("dismiss_item", "send_to_agent"):
            await asyncio.to_thread(_recheck, uid, action, args, confirmed)
            if action == "dismiss_item":
                await asyncio.to_thread(assistant.acknowledge, uid, args["ack"])
                return "Dismissed. No message was sent."
            from . import assistant_agents

            return await assistant_agents.send(uid, args, item_id)
        if action in assistant_management.ACTIONS:
            settings = await asyncio.to_thread(_recheck, uid, action, args)
            if action == "create_project" and "text" in args and not await asyncio.to_thread(assistant_brain.default_model, uid):
                raise ActionError("no model to start the chat with; choose one first")
            applied = await asyncio.to_thread(assistant_management.apply, uid, settings, action, args, item_id)
            if action == "set_machine_enabled":
                if not args["enabled"]:
                    await assistant_management.disconnect(uid, args["machine"], applied)
                return f"{'Enabled' if args['enabled'] else 'Disabled'} machine [{args['machine']}]."
            if action != "create_project":
                return applied
            message = f"Created project {args['name']} [{applied['project']}]."
            if "text" in args:
                message += " " + await _execute(uid, "start_chat", {**applied, "text": args["text"]},
                                                 proposal_id=proposal_id, confirmed=True)
            return message
        if action == "send_to_chat":
            await asyncio.to_thread(_recheck, uid, action, args, confirmed)
            target = await asyncio.to_thread(_target, uid, args["chat"])
            if "destination" in args:
                target["title"] = _send_label(args["destination"])
            name = (await asyncio.to_thread(assistant.profile, uid))["name"]
            body = origin_line(name) + "\n" + args["text"]
            if args.get("mode") == "steer":
                result = await asyncio.to_thread(chat_run_state.steer_turn, uid, target["id"], body, turn_id,
                                                 expected_run_id=args["run_id"])
                active = result["thread"].get("run")
                if active and active["id"] == args["run_id"] and active["status"] == "queued":
                    await chat_runs.start(chat_runs.internal_request(uid), await _owner(uid), active)
                return f"Delivered into the running turn of {target['title']} [{target['public_id']}]."
            return await _queue(uid, target, body, item_id)
        if action == "start_chat":
            from . import chat_titles

            await asyncio.to_thread(_recheck, uid, action, args, confirmed)
            project = await asyncio.to_thread(assistant_management.project, uid, args["project"], start=True) \
                if args.get("project") else None
            if project and project["target"] != args["target"]:
                raise ActionError("the project changed; ask again")
            model = (project["default_model"] if project else "") or await asyncio.to_thread(
                assistant_brain.default_model, uid)
            if not model:
                raise ActionError("no model to start the chat with; the user has not used one yet")
            kind = {"kind": "project", "host_id": project["host_id"], "project_id": project["id"]} if project else {}
            view = await asyncio.to_thread(chat_threads.create_thread, uid, model=model,
                                           command_id=item_id + ":create", bypass_permissions=False,
                                           auto_permissions=False, internal=True, **kind)
            if (view["revision"] or view["archived"] or view["bypass_permissions"] or view["auto_permissions"]
                    or view["project_id"] != kind.get("project_id") or view["host_id"] != kind.get("host_id")):
                raise ActionError("the new chat changed; ask again")
            await asyncio.to_thread(_recheck, uid, action, args, confirmed)
            pk = await asyncio.to_thread(chat_threads.resolve_thread_pk, uid, view["id"])
            name = (await asyncio.to_thread(assistant.profile, uid))["name"]
            result = await asyncio.to_thread(chat_run_state.start_turn, uid, pk, origin_line(name) + "\n" + args["text"],
                                             view["revision"], turn_id, auto_title=True,
                                             assistant_start=_binding(view["id"], args))
            if result.get("run"):
                await chat_runs.start(chat_runs.internal_request(uid), await _owner(uid), result["run"])
                chat_titles.notify(pk)
            return f"Started a new chat [{view['id']}]."
        if action in ("stop_run", "resume_run"):
            target = await asyncio.to_thread(_target, uid, args["chat"])
            await asyncio.to_thread(_recheck, uid, action, args, confirmed)
            run_id = args.get("run_id")
            if action == "stop_run":
                if not run_id:
                    return f"Nothing is running in {target['title']} [{target['public_id']}]."
                await asyncio.to_thread(chat_queue.hold, uid, target["id"])
                await chat_runs.cancel_wait(uid, run_id, tree=True, by_user=True)
                return f"Stopped the run in {target['title']} [{target['public_id']}]."
            if not run_id:
                raise ActionError(f"{target['title']} has no interrupted or stopped run to resume")
            run = await asyncio.to_thread(chat_recovery.resume_run, uid, run_id)
            if run and run["status"] == "queued":
                await chat_runs.start(chat_runs.internal_request(uid), await _owner(uid), run)
            return f"Resumed {target['title']} [{target['public_id']}]."
        if action == "answer_ask":
            await asyncio.to_thread(_recheck, uid, action, args, confirmed)
            row = await asyncio.to_thread(_ask_row, uid, args["ask_id"])
            if row is None or permissions.user_only(row) or assistant_management._stamp(row) != args["target"]:
                raise ActionError("only the user can answer this ask")
            payload = await asyncio.to_thread(permissions.resolve, uid, int(row["thread_id"]), row["id"],
                                              args["decision"])
            logger.info("Assistant answered permission ask %s for user %s: %s (now %s)",
                        row["id"], uid, args["decision"], payload["status"])
            if payload["status"] not in ("allowed", "denied") or payload["decision"] != args["decision"]:
                return f"That ask was already {payload['status']}."
            return ("Allowed once" if args["decision"] == "allow" else "Denied") + \
                f": {row['command'] or row['path'] or row['tool']}."
    except chats.ChatValidationError as exc:
        raise ActionError(str(exc.detail)) from None
    except (LookupError, ValueError) as exc:
        if isinstance(exc, ActionError):
            raise
        raise ActionError(str(exc)) from None
    raise ActionError("unknown action")


# --- proposals ---

def _key() -> bytes:
    return hashlib.sha256(b"fuse.assistant-proposal.v1\0" + app_settings.app_secret.encode()).digest()


def _canonical(args: dict) -> str:
    return json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sign(user_id: int, ident: str, action: str, args: dict, exp: int, origin=None) -> str:
    message = "\n".join((ident, action, _canonical(args), str(int(user_id)), str(int(exp))))
    if origin is not None:
        message += f"\nthread:{origin}"
    return hmac.new(_key(), message.encode(), hashlib.sha256).hexdigest()


def propose(user_id: int, action: str, checked: dict, *, origin=None) -> dict:
    """The card a suggest-level call returns: {id, action, summary, args, exp, sig}."""
    ident = "ap_" + uuid4().hex
    exp = int(time.time()) + PROPOSAL_TTL_S
    return {"id": ident, "action": action, "summary": checked["summary"], "args": checked["args"], "exp": exp,
            **({"origin": origin} if origin is not None else {}),
            "sig": sign(user_id, ident, action, checked["args"], exp, origin)}


def _binding(chat, args):
    return {"chat": chat, "objective": hashlib.sha256(args["text"].encode()).hexdigest(), "target": args.get("target")}


def _claim(user_id: int, ident: str, result=None, *, action=None, args=None, summarize=False, origin=None) -> bool:
    """Dismiss and Confirm compete for the same unique receipt."""
    from . import chats, secret_guard
    from .push import _redact_secrets

    if delegates(action, args):
        # Write the return address before dispatch: even a very fast child or
        # a lost start acknowledgement must resolve to this exact request.
        profile = db.fetchone("SELECT thread_id FROM assistant_profiles WHERE user_id=?", (user_id,))
        if origin is not None and (not profile or profile["thread_id"] != origin):
            raise ActionError("the assistant conversation changed; ask again")
        if profile and (profile["thread_id"] or action == "send_to_chat"):
            title = args.get("text") or "Follow chat"
            title = _redact_secrets(secret_guard.mask_text(secret_guard.map_for(user_id), title))
            mode = args.get("delivery", "detached" if args.get("mode") == "steer" else "await")
            delegation = {"assistant_thread": profile["thread_id"], "title": _quote(title), "delivery": mode, "at": db.now()}
            if summarize and mode == "await":
                delegation["summarize"] = True
            if action == "send_to_chat":
                delegation.update(_binding(args["chat"], args))
            if action == "follow_chat":
                delegation["run_id"] = args["run_id"]
            result = {"pending": True, "delegation": delegation}
    try:
        with chat_tx.transaction() as conn:
            fingerprint, previous = chat_tx.command(conn, user_id, _LEDGER + ident, ["assistant-action", ident])
            if previous is not None:
                return False
            chat_tx.remember(conn, user_id, _LEDGER + ident, fingerprint, result or {"pending": True})
            if result and result.get("state") == "dismissed":
                # Longer-lived than the replay ledger: never repaint a declined card after pruning.
                assistant_decisions._save(conn, user_id, "declined:" + ident)
                assistant_decisions.changed(conn, user_id, ident)
    except chats.ChatValidationError:
        return False  # the same proposal is being confirmed right now
    return True


def status(uid: int, ident: str) -> dict:
    """Only the decision, never prior chat content after a change of reach."""
    row = db.fetchone("SELECT result FROM chat_commands WHERE user_id=? AND command_id=?",
                      (int(uid), _LEDGER + ident))
    if not row:
        return {"state": "no_receipt"}
    result = json.loads(row["result"])
    decision = {"state": "done" if result.get("executed") else result.get("state", "unverified")}
    if result.get("delegation"):
        item = next((card for card in delegations(uid) if card["id"] == ident), None)
        decision["work_status"] = item["status"] if item else "unavailable"
    return decision


def receipts(uid: int) -> dict:
    rows = db.fetchall("SELECT command_id, result FROM chat_commands WHERE user_id=? AND command_id LIKE ?",
                       (int(uid), _LEDGER + "ap_%"))
    out = {}
    for row in rows:
        receipt = json.loads(row["result"])
        if receipt == {"executed": True}:  # cards confirmed before results were retained
            receipt = {"state": "done", "text": "Already done."}
        if isinstance(receipt, dict) and receipt.get("state") in ("done", "dismissed"):
            out[row["command_id"][len(_LEDGER):]] = {"state": receipt["state"], "text": receipt["text"]}
    return out


def _settle(conn, uid, ident, text):
    key = (uid, _LEDGER + ident)
    claim = conn.execute("SELECT result FROM chat_commands WHERE user_id=? AND command_id=?", key).fetchone()
    if not claim:
        return
    receipt = json.loads(claim["result"])
    receipt.pop("pending", None)
    receipt.update(state="done", text=text)
    conn.execute("UPDATE chat_commands SET result=? WHERE user_id=? AND command_id=?", (chat_tx.dumps(receipt), *key))
    chat_tx._board_changed(uid)


def _finish(uid: int, ident: str, text: str) -> None:
    with chat_tx.transaction() as conn:
        _settle(conn, uid, ident, text)


def _unclaim(user_id: int, ident: str) -> None:
    """A turn or queued message can commit before its wake or notification fails."""
    from . import chat_queue

    item_id = "as-" + ident
    with chat_tx.transaction() as conn:
        if (conn.execute("SELECT 1 FROM chat_commands WHERE user_id=? AND command_id=?",
                         (user_id, chat_queue.command_id(item_id))).fetchone()
                or conn.execute("SELECT 1 FROM chat_queue WHERE user_id=? AND id=?", (user_id, item_id)).fetchone()):
            _settle(conn, user_id, ident, "Message saved; check the chat for progress.")
            return
        conn.execute("DELETE FROM chat_commands WHERE user_id=? AND command_id=?", (user_id, _LEDGER + ident))


def admit_handoff(conn, uid, thread, item, text, *, first=None):
    """Check the locked chat against the original handoff, not a fresh choice of destination."""
    receipt = conn.execute("SELECT JSON_QUERY(result,'$.delegation') AS meta FROM chat_commands "
                           "WHERE user_id=? AND command_id=?" + db.for_update(conn),
                           (uid, _LEDGER + item.removeprefix("as-"))).fetchone()
    meta = json.loads(receipt["meta"]) if receipt and receipt["meta"] else {}
    profile = assistant._row(conn, uid, lock=True)
    if (not profile or (meta and meta.get("assistant_thread") != profile["thread_id"])
            or (profile["thread_id"] and not assistant._own_thread(conn, uid, profile["thread_id"]))):
        raise ActionError("the assistant conversation changed; ask again")
    if first is not None and (thread["revision"] or thread["bypass_permissions"] or thread["auto_permissions"]):
        raise ActionError("the new chat changed; ask again")
    project = _chat_project(uid, thread, conn)
    level = assistant_brain.level_for(assistant._settings(profile["settings"]), thread["project_id"])
    # Confirmed cards have ap_ ids. Unconfirmed workspace actions still need Act at admission.
    need = "suggest" if item.startswith("as-ap_") else "act"
    binding = first if first is not None else meta
    header, _, objective = text.partition("\n")
    if (not assistant_brain.reaches(level, need) or thread["public_id"] != binding.get("chat")
            or (project["target"] if project else None) != binding.get("target")
            or header != origin_line(profile["name"]) or not objective
            or hashlib.sha256(objective.encode()).hexdigest() != binding.get("objective")):
        raise ActionError("Handoff or access changed. Review the chat instead.")
    return project


def admit_queued(conn, uid, thread, item, body):
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or body != {"text": text, "attachments": [], "model": None, "tools": None,
                                            "context": None, "reasoning_effort": None}:
        raise ActionError("Queued message changed. Review the chat instead.")
    admit_handoff(conn, uid, thread, item, text)


def release_held(uid: int, ident: str) -> int:
    """Unhold only the original server-side handoff. Never recreate a missing queue row."""
    from . import chat_queue

    item = "as-" + ident
    with chat_tx.transaction() as conn:
        # Match turn admission's lock order: thread, queue, then the claim and profile.
        thread = conn.execute(
            """SELECT id,project_id,public_id,host_id,kind,archived FROM chat_threads
               WHERE user_id=? AND public_id=(
                   SELECT JSON_VALUE(c.result,'$.delegation.chat') FROM chat_commands c
                   JOIN assistant_profiles a ON a.user_id=c.user_id
                   WHERE c.user_id=? AND c.command_id=?
                   AND JSON_VALUE(c.result,'$.delegation.assistant_thread')=a.thread_id)""" + db.for_update(conn),
            (uid, uid, _LEDGER + ident)).fetchone()
        row = thread and conn.execute("SELECT body FROM chat_queue WHERE thread_id=? AND user_id=? AND id=? AND held=1"
                                      + db.for_update(conn), (thread["id"], uid, item)).fetchone()
        if not row or conn.execute("SELECT 1 FROM chat_commands WHERE user_id=? AND command_id=?" + db.for_update(conn),
                                   (uid, chat_queue.command_id(item))).fetchone():
            raise ActionError("This handoff is no longer on hold.")
        admit_queued(conn, uid, thread, item, json.loads(row["body"]))
        conn.execute("UPDATE chat_queue SET held=0, updated_at=? WHERE thread_id=? AND user_id=? AND id=?",
                     (db.now(), thread["id"], uid, item))
        chat_tx._board_changed(uid)
        return thread["id"]


def _verified(uid, raw):
    proposal = raw.get("proposal") if isinstance(raw, dict) and isinstance(raw.get("proposal"), dict) else raw
    if not isinstance(proposal, dict):
        return None
    ident, action, args, exp, sig = (proposal.get(k) for k in ("id", "action", "args", "exp", "sig"))
    origin = proposal.get("origin")
    if not (isinstance(ident, str) and ident.startswith("ap_") and len(ident) <= 64 and action in ACTIONS
            and isinstance(args, dict) and type(exp) is int and isinstance(sig, str) and sig.isascii() and ident.isascii()
            and (origin is None or type(origin) is int)
            and hmac.compare_digest(sign(uid, ident, action, args, exp, origin), sig)):
        return None
    if origin is not None and not db.fetchone("SELECT 1 FROM assistant_profiles WHERE user_id=? AND thread_id=?",
                                              (uid, origin)):
        return None
    return proposal


def dismiss(uid: int, proposal) -> dict:
    card = _verified(int(uid), proposal)
    if not card:
        return {"ok": False, "error": "invalid proposal"}
    if card["exp"] < time.time():
        return {"ok": False, "error": "this proposal expired; ask again"}
    profile = db.fetchone("SELECT thread_id FROM assistant_profiles WHERE user_id=?", (uid,))
    result = {"state": "dismissed", "text": "Dismissed."}
    record = {**result, "action": card["action"], "assistant_thread": profile["thread_id"] if profile else None}
    if not _claim(int(uid), card["id"], record):
        return {"ok": False, "error": "already done"}
    return {"ok": True, **result}


async def confirm(user_id, raw) -> tuple[int, dict]:
    """POST /assistant/actions: (status, {ok, result_text} or {ok, error})."""
    uid = int(user_id)
    card = await asyncio.to_thread(_verified, uid, raw)
    if not card:
        return 400, {"ok": False, "error": "invalid proposal"}
    if card["exp"] < time.time():
        return 200, {"ok": False, "error": "this proposal expired; ask again"}
    ident, action, args = card["id"], card["action"], card["args"]
    summarize = raw.get("proposal") is card and raw.get("summarize") is True
    try:
        await asyncio.to_thread(_recheck, uid, action, args)
        if not await asyncio.to_thread(_claim, uid, ident, action=action, args=args, summarize=summarize,
                                       origin=card.get("origin")):
            return 200, {"ok": False, "error": "already done"}
    except ActionError as exc:
        if await asyncio.to_thread(db.fetchone, "SELECT 1 FROM chat_commands WHERE user_id=? AND command_id=?",
                                   (uid, _LEDGER + ident)):
            return 200, {"ok": False, "error": "already done"}
        return 200, {"ok": False, "error": str(exc)}
    try:
        text = await _execute(uid, action, args, proposal_id=ident, confirmed=True)
    except ActionError as exc:
        await asyncio.to_thread(_unclaim, uid, ident)
        return 200, {"ok": False, "error": str(exc)}
    except Exception:
        # Sends, projects and new chats have durable downstream dedupe keys.
        if action in ("send_to_chat", "start_chat", "create_project"):
            await asyncio.to_thread(_unclaim, uid, ident)
        else:
            await asyncio.to_thread(_finish, uid, ident, "Could not verify the result; check before trying again.")
        logger.exception("Assistant action %s failed for user %s", action, uid)
        return 200, {"ok": False, "error": "the action failed"}
    await asyncio.to_thread(_finish, uid, ident, text)
    return 200, {"ok": True, "result_text": text}
