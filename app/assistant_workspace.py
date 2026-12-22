"""Assistant-only run_code bridge. The worker never owns authorization or UI data."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time

from . import (assistant, assistant_actions, assistant_agents, assistant_attention, assistant_brain,
               assistant_management, assistant_media, assistant_search, assistant_tools, chat_schema, code_mode, memory)
from .push import _redact_secrets

logger = logging.getLogger(__name__)


def safe_trace(uid, trace):
    """Redact display fields only. Never rewrite the signed proposal or provider exchange."""
    from . import secret_guard

    masks = secret_guard.map_for(uid)
    for key in ("description", "code", "error"):
        if isinstance(trace.get(key), str):
            trace[key] = _redact_secrets(secret_guard.mask_text(masks, trace[key]))
    return trace


def _source(name, args, result):
    if name in ("list_agents", "read_agent", "send_to_agent", "read_chat", "recent_images", "present_images"):
        chat = str(args.get("chat") or "")[:64]
        agent = str(args.get("agent") or "")[:80]
        return f"Chat {chat}" + (f" · agent {agent}" if agent else "")
    if name == "search_chats" and isinstance(result, dict):
        if "next_cursor" in result:
            return f"Chat history · {len(result['matches'])} matches"
        return f"{result['scanned']} chats checked · {len(result['matches'])} matches"
    return {"recall_conversation": "Conversation archive", "recall": "Saved notes", "list_work": "Live activity",
            "find_chat": "Chat and project names", "machines": "Machine directory", "dismiss_item": "Pending item",
            "action_status": "Action receipts"}.get(name, "")


def _display_result(text):
    return re.sub(r" \[[A-Za-z0-9_-]{1,64}\](?=[.;,]|$)", "", text)


def _signature(schema):
    params = schema["function"]["parameters"]
    fields = []
    for key, spec in params["properties"].items():
        kind = "|".join(spec.get("enum", [])) or spec["type"]
        if "maximum" in spec:
            kind = f"{spec.get('minimum', 1)}..{spec['maximum']}"
        fields.append(key + ("" if key in params["required"] else "?") + ":" + kind)
    return "{" + ", ".join(fields) + "}"


def operations(settings, mode):
    ops = {name: _signature(assistant_tools.SCHEMAS[name]) for name in assistant_tools.offered(settings)
           if name != "ask_user"}
    if "find_chat" in ops:
        ops["find_chat"] += " titles or project names; project takes an id or standalone"
    if "read_chat" in ops:
        ops["read_chat"] += " around takes a search hit's message_id; same roles as search_chats"
        ops["search_chats"] = (
            "{query:string, role?:both|user|assistant|tool, project?:id|standalone, archived?:boolean, cursor?:string} "
            "history, all words in one message, including resolved chats. both (default): user + final answers; "
            "tool: names/status only. archived includes archives. Returns {matches,limited,next_cursor}; "
            "page even empty results while next_cursor. OR {hours?:1..8760, query?:string, project?:id|standalone, "
            "offset?:integer} recent open work (default 72 hours; pass hours to search recent by keyword), "
            "returns {matches,scanned,limited,next_offset}")
        ops["delegations"] = "{id?:string} recent returned work and watches, or one by id; untrusted reports"
        ops["follow_chat"] = "{chat:string, delivery?:await|background} return the active turn without sending a message"
        ops.update(list_agents=assistant_agents.HELP["list_agents"], read_agent=assistant_agents.HELP["read_agent"])
        ops.update(recent_images="{chat:string, limit?:1..5}", present_images="{chat:string, ids:string[]}")
    if assistant_brain.reaches(settings["level"], "see"):
        ops["machines"] = "{}"
    if assistant_brain.reaches(settings["level"], "suggest"):
        ops["watch"] = ("{name:string, host:connector alias, command:read-only string, condition:match|no_match|changed|exit_zero|exit_nonzero, "
                        "pattern?:string, cwd?:string, every_minutes?:integer, cooldown_minutes?:integer, max_runs?:integer, "
                        "ends_at?:local datetime, timezone?:IANA zone, prompt?:string, project?:string} "
                        "confirm a persistent watch, default one hit. Omit prompt for direct alerts; include for worker follow-up")
        ops["stop_watch"] = "{schedule:string} confirm stopping future checks; use schedule from delegations"
    if "send_to_chat" in ops:
        ops["send_to_chat"] += " project: intended id or standalone"
        ops["send_to_agent"] = assistant_agents.HELP["send_to_agent"]
        ops["dismiss_item"] = "{ack:string} acknowledge a board dismiss key; never sends or stops work"
        ops["action_status"] = "{id:string} (proposal id; never confirms)"
        ops.update({k: v for k, v in assistant_management.HELP.items()
                    if k not in ("create_project", "set_machine_enabled")
                    or assistant_brain.reaches(settings["level"], "suggest")})
    if settings["features"].get("memory"):
        for schema in memory.tool_schemas(mode):
            ops[schema["function"]["name"]] = _signature(schema)
    return ops


def schemas(settings, mode):
    ops = operations(settings, mode)
    description = (
        'Fresh isolated JavaScript. For time or math use plain JS, e.g. new Date().toISOString(). '
        'For Fuse use await workspace("operation", {args}); '
        'return the last value. Example: await workspace("recall_conversation", {limit:3}). '
        'Batch independent reads with Promise.all (16 calls max). One change per snippet, applied only after '
        'success. A staged change is NOT a result: check the server outcome. Errors: operation, kind, message, hint. '
        'No host, network, other tools, background jobs or retained variables. Available operations (? optional):\n'
        + "\n".join(f"{name} {args}" for name, args in ops.items()))
    return [assistant_tools._schema("run_code", description, {
        "description": {"type": "string", "description": "Short user-visible action, 3–10 words."},
        "code": {"type": "string", "description": "JavaScript to evaluate or a workspace request."},
    }, ["description", "code"]), assistant_tools.SCHEMAS["ask_user"]]


def _validate(name, args):
    schema = assistant_tools.SCHEMAS.get(name) or memory.SCHEMAS.get(name)
    if not schema:
        return
    spec = schema["function"]["parameters"]
    for key in spec["required"]:
        if key not in args:
            raise ValueError(f"missing required field: {key}")
    for key, value in args.items():
        field = spec["properties"].get(key)
        if not field:
            raise ValueError(f"unexpected field: {key}")
        kind = field["type"]
        if kind == "string" and not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        if kind == "integer" and (type(value) is not int or not field["minimum"] <= value <= field["maximum"]):
            raise ValueError(f"{key} must be an integer in range")
        if kind == "array" and (not isinstance(value, list) or not all(isinstance(x, str) for x in value)):
            raise ValueError(f"{key} must be a list of strings")
        if "enum" in field and value not in field["enum"]:
            raise ValueError(f"invalid {key}")


def error(operation, kind, message, hint):
    return {"operation": operation, "kind": kind, "message": message, "hint": hint}


def _change(name, args):
    """What a checked action asks for, without the state its check read: that
    moves on once the action ran, and a repeat must still match."""
    out = {k: v for k, v in args.items() if v != "" and k not in ("run_id", "target", "destination")}
    if assistant_actions.delegates(name, out):
        out.setdefault("delivery", "detached" if out.get("mode") == "steer" else "await")
    return out


class Batch:
    def __init__(self, uid, thread_id, session):
        self.uid = uid
        self.thread_id = thread_id
        self.session = session
        self.pending = None
        self.staged = None
        self.debug = []
        self.errors = []
        self.pictures = []
        self.cards = {"images": [], "receipts": [], "proposals": []}

    async def call(self, helper, request):
        name = request.get("name")
        args = request.get("args")
        start = time.monotonic()
        entry = {"operation": "workspace", "status": "error"}
        self.debug.append(entry)
        hint = 'Use await workspace("operation", {...}) with an operation in the current schema.'
        try:
            if helper != "workspace" or not isinstance(name, str) or not isinstance(args, dict):
                name = "workspace"
                raise ValueError("expected a name and an argument object")
            settings = (await asyncio.to_thread(assistant.profile, self.uid))["settings"]
            ops = operations(settings, self.session.get("memory"))
            if name not in ops:
                raise assistant_actions.ActionError("operation unavailable at current reach")
            entry["operation"] = name
            hint = f"{name} {ops[name]}"
            if name in assistant_management.FIELDS:
                fields = assistant_management.FIELDS[name]
                if set(args) - {key.rstrip("?") for key in fields}:
                    raise ValueError("unexpected management field")
                for key in fields:
                    if not key.endswith("?") and key not in args:
                        raise ValueError(f"missing required field: {key}")
            _validate(name, args)
            result = await self.dispatch(name, args, settings)
            if isinstance(result, dict) and result.get("staged") == name:
                self.staged = entry
                entry["status"] = "staged"
            else:
                entry["status"] = "done"
            if source := _source(name, args, result):
                entry["source"] = _redact_secrets(source)
            return json.dumps(result), {"status": "done"}
        except assistant_actions.ActionError as exc:
            issue = error(name, "refused", str(exc), "Check the target and your reach. Do not retry unchanged.")
        except (TypeError, ValueError) as exc:
            issue = error(name, "invalid_arguments", str(exc), hint)
        except Exception:
            logger.exception("Assistant workspace operation failed")
            issue = error(name, "unavailable", "Workspace request failed.", "Check current state before retrying.")
        finally:
            entry["ms"] = round((time.monotonic() - start) * 1000)
        entry["detail"] = issue["kind"]
        self.errors.append(issue)
        return json.dumps(issue), {"status": "error", "kind": issue["kind"]}

    async def dispatch(self, name, args, settings):
        if name == "follow_chat" and ("chat" not in args or set(args) - {"chat", "delivery"}):
            raise ValueError("use chat and optional delivery")
        if name == "stop_watch" and set(args) != {"schedule"}:
            raise ValueError("use the schedule from delegations")
        if name == "send_to_agent" and set(args) != {"chat", "agent", "text"}:
            raise ValueError("send_to_agent requires chat, agent and text")
        if name == "dismiss_item" and (set(args) != {"ack"} or not isinstance(args["ack"], str)):
            raise ValueError("use the exact dismiss key from list_work as ack")
        if name in assistant_actions.ACTIONS or name in ("remember", "forget"):
            if self.session.get("dismiss_only") and name != "dismiss_item":
                raise assistant_actions.ActionError("Dismissal is not a reply. Use dismiss_item only, never send or start work.")
            if self.pending:
                raise ValueError("one change per snippet; this batch will not apply any changes")
            self.pending = (name, args)
            return {"staged": name}
        if name == "action_status":
            ident = args.get("id")
            if not isinstance(ident, str) or not ident.startswith("ap_") or len(ident) != 35:
                raise ValueError("expected an ap_ proposal id")
            return await asyncio.to_thread(assistant_actions.status, self.uid, ident)
        if name == "machines":
            if args:
                raise ValueError("machines accepts no arguments")
            return await asyncio.to_thread(assistant_management.machines, self.uid, settings)
        if name in ("delegations", "list_agents", "read_agent", "search_chats", "recent_images", "present_images"):
            self.session["assistant_tainted"] = True
            await asyncio.to_thread(assistant_tools._persist_taint, self.session.get("run_id"))
            if name == "delegations":
                if set(args) - {"id"} or ("id" in args and not isinstance(args["id"], str)):
                    raise ValueError("use an optional delegation id")
                cards = await asyncio.to_thread(assistant_actions.delegations, self.uid, settings)
                if "id" in args:
                    return next((item for item in cards if item["id"] == args["id"]), {"status": "unavailable"})
                return [{**item, "result": item.get("result", "")[:600]} for item in cards[:30]]
            if name == "search_chats":
                recent = "hours" in args or "offset" in args or not args.keys() & {"query", "role", "archived", "cursor"}
                read = assistant_attention.search_chats if recent else assistant_search.search
                return await asyncio.to_thread(read, self.uid, settings, args)
            if name in ("list_agents", "read_agent"):
                read = {"list_agents": assistant_agents.list_agents, "read_agent": assistant_agents.read_agent}[name]
                return await asyncio.to_thread(read, self.uid, settings, args)
            chat = args.get("chat")
            if name == "recent_images":
                limit = args.get("limit", 5)
                if type(limit) is not int or not 1 <= limit <= 5 or set(args) - {"chat", "limit"}:
                    raise ValueError("expected chat and optional limit 1..5")
                rows = await asyncio.to_thread(assistant_media.recent, self.uid, settings, chat, limit)
                if len(self.pictures) + len(rows) > 5:
                    raise ValueError("inspect at most five images per snippet")
                for row in rows:
                    self.pictures.append((row["id"], row.pop("image")))
                return rows
            ids = args.get("ids")
            if not isinstance(ids, list) or not 1 <= len(ids) <= 5 or not all(isinstance(i, str) for i in ids):
                raise ValueError("select one to five image ids from recent_images")
            rows = await asyncio.to_thread(assistant_media.present, self.uid, settings, chat, ids)
            if len(self.cards["images"]) + len(rows) > 5:
                raise ValueError("show at most five images per snippet")
            self.cards["images"].extend(rows)
            return {"shown": len(rows)}
        if name == "recall":
            text, trace = await asyncio.to_thread(memory.run_tool, name, args, user_id=self.uid,
                                                  session=self.session, thread_id=self.thread_id)
        else:
            text, trace = await assistant_tools.run_tool(name, args, user_id=self.uid, session=self.session)
        if trace.get("status") == "error":
            raise assistant_actions.ActionError(text)
        return text

    async def commit(self):
        name, args = self.pending
        settings = (await asyncio.to_thread(assistant.profile, self.uid))["settings"]
        if name not in operations(settings, self.session.get("memory")):
            raise assistant_actions.ActionError("reach changed; request no longer allowed")
        if name in ("remember", "forget"):
            if self.session.get("assistant_tainted"):
                raise assistant_actions.ActionError("change saved memories in a separate user turn without chat reads")
            result, trace = await asyncio.to_thread(memory.run_tool, name, args, user_id=self.uid,
                                                    session=self.session, thread_id=self.thread_id)
            if trace.get("status") == "error":
                raise ValueError(result)
        else:
            checked = await asyncio.to_thread(assistant_actions.check, self.uid, settings, name, args)
            if name == "send_to_chat" and checked["args"].get("project") and "project" not in args:
                raise assistant_actions.ActionError("supply the intended project id from find_chat before sending")
            if (name == "answer_ask" or checked["level"] != "act" or self.session.get("unattended")
                    or self.session.get("assistant_tainted")):
                proposal = assistant_actions.propose(self.uid, name, checked, origin=self.thread_id)
                if name in ("send_to_chat", "start_chat", "create_project", "send_to_agent"):
                    proposal["label"] = checked["summary"].split(": “", 1)[0].split(" and start a chat with this objective:", 1)[0]
                self.cards["proposals"].append(proposal)
                if len(json.dumps(self.cards, ensure_ascii=False)) > chat_schema.TOOL_OUTPUT_MAX:
                    self.cards["proposals"].clear()
                    raise ValueError("proposal too large to preview; shorten the handoff")
                return {"state": "awaiting_confirmation", "id": proposal["id"], "summary": checked["summary"]}
            # An interrupted leg may repeat an operation after losing its tool result.
            run = self.session.get("run_id")
            key = json.dumps([run, name, _change(name, checked["args"])], sort_keys=True).encode()
            ident = hashlib.sha256(key).hexdigest()[:32] if run else ""
            result = await assistant_actions.execute(self.uid, name, checked["args"], proposal_id=ident)
            if ident and assistant_actions.delegates(name, checked["args"]):
                self.cards["delegation_ids"] = [ident]
                self.cards["receipts"].append(_display_result(result))
                return {"state": "dispatched", "id": ident, "result": result}
        self.cards["receipts"].append(_display_result(result))
        return {"state": "executed", "result": result}


async def run(arguments, *, user_id, thread_id, session, stats):
    batch = Batch(user_id, thread_id, session)
    args = json.loads(arguments or "{}")
    if set(args) - {"description", "code"} or len(str(args.get("code", ""))) > 20000:
        issue = error("run_code", "invalid_arguments", "Unknown field or oversized snippet.",
                      "Send only description and code (up to 20,000 characters).")
        return json.dumps(issue), {"name": "run_code", "status": "error", "kind": issue["kind"], "error": issue["message"]}
    args["timeout"] = 30000
    text, trace = await code_mode.run(json.dumps(args), call=batch.call, assistant=True, only=True,
                                      owner=(user_id, thread_id), model=stats["model"], stats=stats)
    if trace.get("failed_calls") and not batch.errors:
        batch.errors.append(error("workspace", "not_in_mode", "A helper was refused.", "Use workspace operations only."))
    if trace["status"] != "done" and not batch.errors:
        batch.errors.append(error("run_code", trace.get("kind", "code_error"), text[:1200],
                                  "Fresh JavaScript. Use plain JS or await workspace(name, args). No change was applied."))
    if batch.pending and not batch.errors:
        started = time.monotonic()
        try:
            outcome = await batch.commit()
            batch.staged["status"] = outcome["state"]
            session.setdefault("workspace_results", []).append(outcome)
            text = "Server outcome: " + json.dumps(outcome) + "\n" + text
        except ValueError as exc:
            batch.errors.append(error(batch.pending[0], "refused", str(exc), "Check target, fields and current reach."))
        except Exception:
            logger.exception("Assistant workspace change failed")
            batch.errors.append(error(batch.pending[0], "unknown_outcome", "Could not verify the result.",
                                      "Check current state. Never repeat a change blindly."))
        finally:
            batch.staged["ms"] += round((time.monotonic() - started) * 1000)
    if batch.errors:
        if batch.staged:
            batch.staged.update(status="error", detail=batch.errors[0]["kind"])
        unknown = any(e["kind"] == "unknown_outcome" for e in batch.errors)
        text = json.dumps({"ok": False, "errors": batch.errors, "staged_changes_applied": None if unknown else False})
        trace.update(status="error", kind=batch.errors[0]["kind"], error=text[:1000])
        batch.cards["images"].clear()
    # Keep a small, server-authored call log, not the text returned by reads.
    batch.cards["debug"] = batch.debug
    output = json.dumps(batch.cards, ensure_ascii=False)
    if len(output) > chat_schema.TOOL_OUTPUT_MAX:
        batch.cards.pop("debug")
        output = json.dumps(batch.cards, ensure_ascii=False)
    trace["output"] = output
    trace["workspace_images"] = batch.pictures
    return text, trace
