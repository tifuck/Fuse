import { lookupVerbs } from '../../chat/traces/history.js';
// tool-headers presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
// Tail: the verb column is one short lower-case word.
const TAIL_VERBS = { Bash: "run", Update: "edit", "Web Search": "web", "Update Todos": "todos", "Stop Task": "stop", Monitor: "watch", Transcript: "history" };
function consoleVerb(name, trace) {
    const verb = baseVerb(name, trace);
    return TAIL_VERBS[verb] || verb.toLowerCase();
  }

function baseVerb(name, trace) {
    if (Object.hasOwn(lookupVerbs, name)) return lookupVerbs[name];
    if (name === "fuse-steer") return "Notice";
    {
      if (name === "grep" || name === "glob") return "Search";
      if (name === "spawn_subagent") return deps.ccAgentType(trace);
      if (name === "run_terminal_command" && deps.ccSedEdit(deps.displayCommand(trace))) return "Update";
    }
    if (deps.isSearchTool(name)) return "Web Search";
    if (name === "fetch_url") return "Fetch";
    if (name === "read_file") return deps.ccImageRead(trace) ? "View" : "Read";
    if (name === "list_dir") return "List";
    if (name === "write_file") return "Write";
    if (name === "copy_file") return "Copy";
    if (name === "search_replace") return "Update";
    if (name === "run_terminal_command") return "Bash";
    if (name === "monitor") return "Monitor";
    if (name === "get_command_output") return "Await";
    if (name === "kill_command") return "Stop Task";
    if (name === "kill_subagent") return "Stop";
    if (name === "spawn_subagent") return "Agent";
    if (name === "get_subagent_output") return trace?.agentReport ? "Agent" : "Await";
    if (name === "list_subagents") return "Agents";
    if (name === "run_code") return "Code";
    if (name === "search_models") return "Models";
    if (name === "load_skill") return "Skill";
    if (name === "propose_skill") return "Draft";
    if (name === "propose_task") return "Task";
    if (name === "grep") return "Grep";
    if (name === "glob") return "Glob";
    if (name === "todo_write") return "Update Todos";
    if (name === "remember") return "Remember";
    if (name === "recall") return "Recall";
    if (name === "forget") return "Forget";
    if (name === "create_artifact" || name === "update_artifact" || name === "edit_artifact" || name === "read_artifact") return "Artifact";
    if (name === "search_tools") return "Tools";
    if (name === "read_transcript") return "Transcript";
    // A name no view knows (a tool that does not exist) shows as it was called, when it is a plain identifier.
    return /^[A-Za-z][A-Za-z0-9_]{0,39}$/.test(String(name || "")) ? String(name) : "Tool";
  }

function toolStateHtml(running, failed, interrupted, statusLabel) {
    const label = statusLabel || (failed ? "Failed" : interrupted ? "Stopped" : running ? "Running" : "Done");
    return `<span class="chat-step-state is-empty" title="${deps.escapeHtml(label)}" aria-hidden="true"></span>`;

  }

function toolOpenHtml(kind, id) {
    if (!id) return '<span class="chat-step-open is-empty" aria-hidden="true">Open</span>';
    const attr = kind === "artifact" ? "data-open-artifact" : "data-open-agent";
    if (kind === "agent") return `<button type="button" class="chat-step-open" data-open-agent="${deps.escapeHtml(id)}" aria-label="Open subagent">Open&nbsp;↗</button>`;
    return `<button type="button" class="chat-step-open" ${attr}="${deps.escapeHtml(id)}" aria-label="Open ${kind === "artifact" ? "artifact" : "subagent"}">Open${(`<span class="chat-open-target">&nbsp;${kind === "artifact" ? "artifact" : "subagent"} ↗</span>`)}</button>`;
  }

function toolCaretHtml(expandable, open) {
    if (!expandable) return '<span class="chat-step-caret is-empty" aria-hidden="true"></span>';
    return `<span class="chat-step-caret" aria-hidden="true">${deps.STEP_CHEVRON}</span>`;
  }

function toolHeadHtml({ line, title, running, failed, interrupted, expandable, open, openKind, openId, kind, statusLabel, openRow, contextHost }) {
    const label = `<span class="chat-step-label"${title ? ` title="${deps.escapeHtml(title)}"` : ""}>${line}</span>`;
    const inner = kind
      ? `<span class="chat-step-copy"><span class="chat-step-kind">${deps.escapeHtml(kind)}</span>${label}</span>`
      : label;
    const copy = expandable
      ? `<button type="button" class="chat-step-toggle" data-step-toggle aria-expanded="${open ? "true" : "false"}">${inner}</button>`
      : openRow
        ? `<button type="button" class="chat-step-toggle is-open-agent" data-open-agent="${deps.escapeHtml(openId || "")}" aria-haspopup="dialog" title="Open subagent">${inner}</button>`
        : `<div class="chat-step-static">${inner}</div>`;
    const caret = expandable
      ? `<button type="button" class="chat-step-caret" data-step-toggle aria-expanded="${open ? "true" : "false"}" aria-label="Toggle details">${deps.STEP_CHEVRON}</button>`
      : openRow
        ? `<span class="chat-step-caret" aria-hidden="true">${deps.STEP_CHEVRON}</span>`
        : toolCaretHtml(false);
    return `<div class="chat-step-head">${copy}${toolStateHtml(running, failed, interrupted, statusLabel)}${toolOpenHtml(openKind, openId)}${caret}` +
      (contextHost && !openId ? `<span class="chat-step-host" title="Machine ${deps.escapeHtml(contextHost)}">@${deps.escapeHtml(contextHost)}</span>` : "") + `</div>`;
  }

  return { consoleVerb, toolStateHtml, toolOpenHtml, toolCaretHtml, toolHeadHtml };
}
