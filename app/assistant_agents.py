"""The assistant may inspect a chat's delegation tree and relay to a live child."""
from __future__ import annotations

from . import assistant, assistant_actions, assistant_brain, assistant_management, assistant_search
from . import chat_children, chat_snapshots, chat_tx, chat_views, db, secret_guard
from .assistant_management import ActionError
from .async_work import durable_call

HELP = {
    "list_agents": "{chat:string} live and recent subagents, including nested ones",
    "read_agent": "{chat:string, agent:string} recent visible text and final report; agent from list_agents",
    "send_to_agent": "{chat:string, agent:string, text:string} follow up with a live subagent only",
}
_LIMIT = 40


def _scope(uid, settings, args, fields, need="read"):
    if not isinstance(args, dict) or set(args) - fields:
        raise ActionError("expected an object with only the listed fields")
    chat = assistant_actions._target(uid, args.get("chat"))
    level = assistant_brain.level_for(settings, chat["project_id"])
    if not assistant_brain.reaches(level, need):
        raise ActionError(f"this needs {need} reach for that chat")
    return chat, level


def _masks(uid):
    masks = secret_guard.map_for(uid)
    if masks.broken:
        raise ActionError("secret protection unavailable")
    return masks


def _rows(uid, chat, *, agent=None, history=False):
    masks = _masks(uid)
    # Bound the candidates before reading any JSON. Walk upwards: a background
    # child can outlive its root turn, but every ancestor must belong to this chat.
    where = "ORDER BY c.status IN ('queued','running') DESC, c.updated_at DESC, c.id DESC LIMIT %s"
    value = _LIMIT + 1
    if agent is not None:
        where, value = "AND c.id=%s", agent
    extra = ""
    if history:
        # Only the requested child's current display snapshot, never the provider
        # transcript, frozen prompt, or a tree's worth of messages.
        extra = """, r.message, r.message_delta,
                    CASE WHEN JSON_VALUE(r.request, '$.display_seed[0].role')='user' THEN
                        JSON_VALUE(r.request, '$.display_seed[0].content') END AS prompt"""
    elif agent is not None:
        extra = ", JSON_VALUE(r.request, '$.agent.delivery_generation') AS generation"
    with db.tx() as conn:
        rows = conn.native(f"""WITH RECURSIVE candidates AS (
                SELECT c.id, c.parent_run_id, c.root_run_id, c.agent_depth FROM chat_runs c
                JOIN chat_threads t ON t.id=c.thread_id AND t.user_id=c.user_id
                LEFT JOIN user_projects j ON j.id=t.project_id AND j.user_id=t.user_id
                WHERE c.user_id=%s AND c.thread_id=%s AND t.project_id <=> %s AND t.kind<>'assistant'
                  AND (t.project_id IS NULL OR j.id IS NOT NULL)
                  AND c.parent_run_id IS NOT NULL AND c.agent_depth>0 {where}
            ), lineage AS (
                SELECT id AS child, id, parent_run_id, root_run_id, agent_depth FROM candidates
                UNION ALL
                SELECT l.child, p.id, p.parent_run_id, p.root_run_id, p.agent_depth
                FROM lineage l JOIN chat_runs p ON p.id=l.parent_run_id
                WHERE p.user_id=%s AND p.thread_id=%s AND p.root_run_id=l.root_run_id
                  AND p.agent_depth=l.agent_depth-1 AND p.agent_depth>=0
            )
            SELECT r.id, r.parent_run_id, r.root_run_id, r.agent_depth, r.status, r.cancel_requested,
                   JSON_VALUE(r.request, '$.agent.description') AS description {extra}
            FROM lineage l JOIN chat_runs r ON r.id=l.child
            WHERE l.id=l.root_run_id AND l.parent_run_id IS NULL AND l.agent_depth=0
            ORDER BY r.status IN ('queued','running') DESC, r.updated_at DESC, r.id DESC""",
                           (uid, chat["id"], chat["project_id"], value, uid, chat["id"])).fetchall()
    for row in rows:
        row["description"] = " ".join(assistant_search.safe(masks, row["description"]).split())[:120]
    return rows


def _one(uid, chat, agent, *, history=False):
    if not isinstance(agent, str) or not agent.strip() or len(agent) > 191:
        raise ActionError("agent must be a run id from list_agents")
    rows = _rows(uid, chat, agent=agent.strip(), history=history)
    if not rows or rows[0]["id"] != agent.strip():
        raise ActionError("no such subagent in that chat")
    return rows[0]


def _info(row):
    return {"agent": row["id"], "parent": row["parent_run_id"], "depth": row["agent_depth"],
            "status": "stopping" if row["cancel_requested"] and row["status"] in chat_tx.ACTIVE else row["status"],
            "description": row["description"]}


def list_agents(uid, settings, args) -> dict:
    chat, _ = _scope(uid, settings, args, {"chat"})
    rows = _rows(uid, chat)
    return {"agents": [_info(row) for row in rows[:_LIMIT]], "limited": len(rows) > _LIMIT}


def _clip(masks, text, limit):
    text = assistant_search.safe(masks, text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def read_agent(uid, settings, args) -> dict:
    chat, _ = _scope(uid, settings, args, {"chat", "agent"})
    row = _one(uid, chat, args.get("agent"), history=True)
    masks = _masks(uid)
    message = chat_snapshots.message(row)
    history = []
    # Use the panel's projection to strip server context and follow-up framing.
    seed = {"messages": [{"role": "user", "content": row["prompt"] or ""}]}
    for item in chat_views.child_display_messages({"request": seed}):
        if item["role"] == "user" and not item.get("auto"):
            history.append({"role": "user", "text": _clip(masks, item["content"], 1200)})
    report = ""
    parts = message.get("segments") or []
    if row["status"] == "completed" and not message.get("error"):
        report = chat_views.final_report_text(message)
        if report:
            # The report already contains all text after the last tool or delivery.
            end = next((i for i in reversed(range(len(parts))) if parts[i].get("type") in ("tool", "delivery")), 0)
            parts = parts[:end]
    texts = [p["text"] for p in parts if p.get("type") == "content" and p.get("text")]
    if not report and not parts and message.get("content"):
        texts.append(message["content"])
    history.extend({"role": "assistant", "text": _clip(masks, text, 800)} for text in texts[-4:])
    return {**_info(row), "history": history, "report": _clip(masks, report, 4000)}


def check_send(uid, settings, args) -> dict:
    chat, level = _scope(uid, settings, args, {"chat", "agent", "text", "target"}, "suggest")
    text = assistant_actions._text(args.get("text"))
    if chat["archived"]:
        raise ActionError("that chat is archived")
    project = chat["project_id"]
    endpoint = assistant_management.project(uid, project, start=True)["target"] if project is not None else None
    row = _one(uid, chat, args.get("agent"))
    if row["status"] not in chat_tx.ACTIVE or row["cancel_requested"]:
        raise ActionError("that subagent is no longer active")
    # Resuming an ended child can reuse its id, even under a different parent.
    stamp = assistant_management._stamp({"project": project, "endpoint": endpoint, "root": row["root_run_id"],
                                         "parent": row["parent_run_id"], "generation": row["generation"]})
    if "target" in args and args["target"] != stamp:
        raise ActionError("the subagent changed; ask again")
    out = {"chat": chat["public_id"], "agent": row["id"], "text": text, "target": stamp}
    quote = assistant_actions._quote
    name = quote(row["description"]) or "subagent"
    return {"args": out, "level": level,
            "expected": (uid, chat["id"], row["parent_run_id"], row["root_run_id"], row["generation"]),
            "summary": f"Send to subagent “{name}” in “{quote(chat['title'])}”: “{quote(text)}”"}


def _deliver(uid, args):
    profile = assistant.profile(uid)
    checked = check_send(uid, profile["settings"], args)
    if checked["args"] != args:
        raise ActionError("the subagent changed; ask again")
    body = assistant_actions.origin_line(profile["name"]) + "\n" + args["text"]
    # message_child can restart a finished child. Only use the live queue,
    # without the flag that claims the user typed this message personally.
    if not chat_children.queue_followup(args["agent"], body, expected=checked["expected"]):
        raise ActionError("the subagent stopped or its follow-up queue is full")
    return "Queued the message for the subagent."


async def send(uid, args, item_id) -> str:
    # The caller's action ledger owns item_id; the queue assigns its own id.
    return await durable_call(_deliver, uid, args)
