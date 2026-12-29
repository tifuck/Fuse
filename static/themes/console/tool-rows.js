import { resultLabel, toolTitle } from '../../chat/traces/semantics.js';
// tool-rows presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function toolImage(trace) {
    const image = trace?.name === "read_file" && trace.image;
    if (!image || !["image/png", "image/jpeg", "image/webp", "image/gif"].includes(image.mime)) return null;
    const safe = { mime: image.mime };
    if (typeof image.preview_url === "string" && /^\/chat\/runs\/[A-Za-z0-9_-]{1,80}\/images\/ts_\d+_\d+(?:_[bc]?\d+)*$/.test(image.preview_url)) {
      safe.preview_url = image.preview_url;
    } else if (typeof image.data === "string" && image.data.length && image.data.length % 4 === 0 &&
        !/[^A-Za-z0-9+/=]/.test(image.data) && /^[^=]*={0,2}$/.test(image.data)) {
      safe.data = image.data;
    } else return null;
    for (const key of ["width", "height", "original_width", "original_height", "frame", "frames"]) {
      if (Number.isSafeInteger(image[key]) && image[key] >= (key === "frame" ? 0 : 1)) safe[key] = image[key];
    }
    if (typeof image.format === "string") safe.format = image.format.slice(0, 32);
    return safe;
  }

// One line for what the image is: "PNG | 640 × 480 | resized from … | frame 2 of 3".
function toolImageInfo(trace) {
    // Without a preview (pruned or never kept) what the image was still shows.
    const raw = trace?.name === "read_file" && trace.image && typeof trace.image === "object" ? trace.image : null;
    const image = toolImage(trace) || (raw && {
      mime: typeof raw.mime === "string" ? raw.mime.slice(0, 40) : "image",
      format: typeof raw.format === "string" ? raw.format.slice(0, 32) : undefined,
      ...Object.fromEntries(["width", "height", "original_width", "original_height", "frame", "frames"]
        .filter((key) => Number.isSafeInteger(raw[key]) && raw[key] >= (key === "frame" ? 0 : 1)).map((key) => [key, raw[key]])),
    });
    if (!image) return "";
    const info = [image.format || image.mime];
    if (image.width && image.height) info.push(`${image.width} × ${image.height}`);
    if (image.original_width && image.original_height && (image.original_width !== image.width || image.original_height !== image.height)) {
      info.push(`resized from ${image.original_width} × ${image.original_height}`);
    }
    if (image.frames > 1 && image.frame != null) info.push(`frame ${image.frame + 1} of ${image.frames}`);
    return info.join(", ");
  }

function toolImageHtml(trace) {
    const image = toolImage(trace);
    if (!image) return '<span class="chat-tool-truncated">Image preview unavailable.</span>';
    return `<figure class="chat-tool-image">${deps.imagePreviewButton({ data: image.preview_url || `data:${image.mime};base64,${image.data}`, name: trace.path || "Image preview" })}</figure>`;
  }

function toolDetailHtml(trace, failed, running) {
    const sections = [];
    const hasImage = trace.name === "read_file" && trace.image && !failed && !running;
    if (hasImage) sections.push(toolImageHtml(trace));
    const error = failed ? deps.ccNotRun(trace) || trace.error || trace.summary || trace.preview || "The tool failed without an error message."
      : ["interrupted", "cancelled"].includes(trace.status) || ["cancelled", "interrupted", "lost"].includes(deps.executionState(trace)) ? trace.error || "" : "";
    if (error) sections.push(deps.failNoteHtml(error));
    const inputs = [trace.command, trace.path, trace.pattern, trace.url, deps.searchQueries(trace).join("\n"), trace.description, trace.title];
    const seen = new Set([error, ...inputs].filter(Boolean).map(deps.normErr));
    const preview = trace.summary && String(trace.summary).startsWith(String(trace.preview || "")) ? "" : trace.preview;
    const authoritativeOutput = typeof trace.output === "string";
    let output = authoritativeOutput ? deps.cleanToolOutput(trace, trace.output) : [preview, trace.summary].filter((value) => {
      const key = deps.normErr(value);
      if (!key || seen.has(key) || key === "still running" || key === "background task started") return false;
      seen.add(key);
      return true;
    }).join("\n\n");
    if (error && deps.normErr(output) === deps.normErr(error)) output = "";
    const outputLabel = { read_file: "Contents", list_dir: "Entries", grep: "Matches", glob: "Matches", search_replace: "Change result", write_file: "Write result", copy_file: "Copy result", spawn_subagent: "Report", get_subagent_output: "Report", monitor: "Events" }[trace.name] || "Output";
    const hasResults = Boolean(trace.results?.length) && (deps.isSearchTool(trace.name) || trace.name === "fetch_url");
    const diff = ["search_replace", "write_file"].includes(trace.name) && !failed
      ? [trace.preview, trace.output].find((value) => deps.looksLikeDiff(value)) : "";
    const fileBody = trace.name === "write_file" && !failed && !diff
      ? (deps.looksLikeDiff(trace.preview) ? "" : String(trace.preview || "").trim()) : "";
    let shownOutput = !hasResults;
    if (hasResults) {
      const snippet = trace.name === "fetch_url" ? String(trace.results[0].snippet || "").trim() : "";
      sections.push(`<section class="chat-tool-section is-sources" data-tool-section="Sources"><span class="chat-tool-section-label visually-hidden">Sources</span>${deps.webResultsHtml(trace.results)}` +
        (snippet ? `<pre class="chat-tool-out">${deps.escapeHtml(deps.toolText(snippet, 1600))}</pre>` : "") + "</section>");
    } else if (diff) {
      shownOutput = false;
      sections.push(`<section class="chat-tool-section is-result is-file" data-tool-section="Changes"><div class="chat-tool-section-head"><span class="chat-tool-section-label">Changes</span>` +
        `<button type="button" class="chat-tool-copy" data-copy-tool aria-label="Copy changes">Copy</button></div>` +
        `<div class="chat-tool-out is-file">${deps.consoleDiffHtml(diff, { numbers: trace.name !== "search_replace" })}</div></section>`);
    } else if (fileBody) {
      shownOutput = false;
      sections.push(`<section class="chat-tool-section is-result is-file" data-tool-section="Contents"><div class="chat-tool-section-head"><span class="chat-tool-section-label">Contents</span>` +
        `<button type="button" class="chat-tool-copy" data-copy-tool aria-label="Copy contents">Copy</button></div>` +
        `<div class="chat-tool-out is-file">${deps.fileBodyHtml(trace, fileBody)}</div></section>`);
    } else if (!failed && output && deps.structuredToolHtml(trace, output) !== null) {
      shownOutput = false;
      const body = deps.structuredToolHtml(trace, output);
      if (body) sections.push(`<section class="chat-tool-section is-result is-structured" data-tool-section="${outputLabel}"><span class="chat-tool-section-label visually-hidden">${outputLabel}</span>${body}</section>`);
    } else if (trace.name === "read_file" && output && !failed) {
      sections.push(`<section class="chat-tool-section is-result is-file" data-tool-section="${outputLabel}"><div class="chat-tool-section-head"><span class="chat-tool-section-label">${outputLabel}</span>` +
        `<button type="button" class="chat-tool-copy" data-copy-tool aria-label="Copy ${outputLabel.toLowerCase()}">Copy</button></div>` +
        `<div class="chat-tool-out is-file">${deps.fileBodyHtml(trace, output)}</div></section>`);
    } else if (output || (trace.command && !failed)) {
      sections.push(detailSectionHtml(outputLabel, output || (running ? "Waiting for output" : "No output"), `${output ? "is-result" : "is-result is-empty"}${deps.isCodeOutputTool(trace.name) ? " is-code" : ""}`, authoritativeOutput ? 24000 : 4000, trace.command || ""));
    }
    if (authoritativeOutput && shownOutput) {
      const note = deps.consoleTruncationNote(trace);
      if (note) sections.push(note);
    } else if (trace.output_truncated && output.length <= 4000) sections.push('<span class="chat-tool-truncated">Output truncated, preview only</span>');
    if (!hasImage && !error && !output && !hasResults && !trace.command && !["todo_write", "create_artifact", "update_artifact", "edit_artifact", "read_artifact"].includes(trace.name)) {
      sections.push(detailSectionHtml("Output", running ? "Waiting for output"
        : trace.child_id && ["spawn_subagent", "get_subagent_output"].includes(trace.name) ? "No inline output. Open agent for its transcript." : "No output", "is-empty"));
    }
    const exit = deps.shellExitCode(trace);
    const work = deps.agentTraceWorkMs(trace);
    const duration = work !== undefined ? work
      : Number.isFinite(trace.execution_duration_ms) ? trace.execution_duration_ms : Number.isFinite(trace.duration_ms) ? trace.duration_ms : trace.latency_ms;
    const state = deps.executionState(trace);
    const queries = deps.searchQueries(trace);
    const meta = [
      trace.host ? `Host ${trace.host}` : "",
      trace.cwd && trace.cwd !== trace.project_root ? `Directory ${trace.cwd}` : trace.cwd && !trace.host ? `Directory ${trace.cwd}` : "",
      trace.path && ["read_file", "write_file", "search_replace", "list_dir", "grep", "glob", "copy_file"].includes(trace.name) ? trace.path : "",
      Number.isFinite(trace.offset) ? `lines ${trace.offset}–${trace.offset + (Number.isFinite(trace.limit) ? trace.limit - 1 : 0)}` : "",
      trace.include ? `include ${trace.include}` : "",
      queries.length > 1 ? queries.join(", ") : "",
      running && trace.progressLabel ? trace.progressLabel : "",
      deps.toolBackground(trace) ? "background" : "",
      state && !["completed", "running"].includes(state) ? state.replace(/_/g, " ") : "",
      trace.wake_state === "dropped" ? "Report not delivered to the main agent" : trace.wake_state === "held" ? "Main agent stopped; report goes with your next message" : trace.wake_state === "retrying" ? "Report pending delivery" : "",
      trace.status === "done" && deps.executionPending(trace) ? "Tool returned; execution continues" : "",
      trace.termination_confirmed === true ? "Termination confirmed" : trace.termination_confirmed === false ? "Termination not confirmed"
        : deps.isShellExecTool(trace.name) && state && !deps.executionPending(trace) ? "Termination unknown" : "",
      trace.version != null ? `v${trace.version}` : "", trace.visibility || "",
      exit !== null ? `exit ${exit}` : "",
      state === "timed_out" && Number.isFinite(trace.timeout_ms) ? `timeout ${deps.humanMs(trace.timeout_ms)}` : "",
      trace.name === "monitor" && Number.isFinite(trace.event_count) ? `${trace.event_count} events` : "",
      trace.name === "todo_write" || duration == null ? "" : work != null ? `Agent worked ${deps.formatTurnDuration(work)}` : deps.humanMs(duration),
      // The id matters when a run did not end cleanly (to find or stop it).
      deps.executionIdentity(trace) && ((state && !["completed", "running"].includes(state)) || trace.termination_confirmed === false) ? `ID ${deps.executionIdentity(trace)}` : "",
    ].filter(Boolean);
    if (meta.length) sections.push(`<div class="chat-tool-context"${deps.executionIdentity(trace) ? ` title="ID ${deps.escapeHtml(deps.executionIdentity(trace))}"` : ""}>${meta.map((value) => `<span>${deps.escapeHtml(value)}</span>`).join("")}</div>`);
    return `<div class="chat-tool-details">${sections.join("")}</div>`;
  }

function detailSectionHtml(label, value, kind = "", cap = 4000, command = "") {
    const text = String(value || "");
    const characters = Array.from(text);
    const clipped = characters.slice(0, cap).join("");
    const ansi = kind.includes("is-result") || kind === "is-command" || kind === "is-error";
    const cmd = command ? `<span class="chat-tool-cmd">$ ${deps.escapeHtml(command)}</span>\n` : "";
    const body = deps.looksLikeDiff(clipped)
      ? `<pre class="chat-tool-out is-diff">${cmd}<code>${deps.highlightCode("diff", clipped)}</code></pre>`
      : `<pre class="chat-tool-out">${cmd}${cmd ? `<span class="chat-tool-text">${ansi ? deps.renderAnsi(clipped) : deps.escapeHtml(clipped)}</span>` : ansi ? deps.renderAnsi(clipped) : deps.escapeHtml(clipped)}</pre>`;
    return `<section class="chat-tool-section ${kind}" data-tool-section="${deps.escapeHtml(label)}"><div class="chat-tool-section-head"><span class="chat-tool-section-label">${deps.escapeHtml(label)}</span>` +
      (command ? `<button type="button" class="chat-tool-copy" data-copy-tool data-copy-value="${deps.escapeHtml(command)}" aria-label="Copy command">Copy command</button>` : "") +
      `<button type="button" class="chat-tool-copy" data-copy-tool aria-label="Copy ${deps.escapeHtml(label.toLowerCase())}">Copy</button></div>` +
      body +
      (characters.length > cap ? `<span class="chat-tool-truncated">Output truncated, showing ${deps.ccTokens(cap)} of ${deps.ccTokens(characters.length)} chars</span>` : "") + "</section>";
  }

function toolRowLabel(trace) {
    const subject = deps.toolSubject(trace);
    return `${deps.toolAction(trace)}${subject ? `: ${subject}` : ""}`;
  }

function toolStepHtml(trace, index, live, open, openMap, opts = {}) {
    const presentation = deps.toolPresentation(trace, live);
    const { running, interrupted, failed } = presentation;
    const artifact = ["create_artifact", "update_artifact", "edit_artifact", "read_artifact"].includes(trace.name);
    const read = trace.name === "fetch_url";
    const search = deps.isSearchTool(trace.name);
    const artifactVerb = { create_artifact: "Create artifact", update_artifact: "Update artifact", edit_artifact: "Edit artifact", read_artifact: "Read artifact" }[trace.name];
    const label = artifact ? `${artifactVerb}: ${trace.title || "artifact"}`
      : read ? `Page read: ${deps.pageHost(trace.url) || "page"}`
      : search ? `Search: ${deps.searchCountFor(trace) === 1 && deps.searchQueries(trace)[0] ? deps.shortToolText(deps.searchQueries(trace)[0], 72) : `${deps.searchCountFor(trace)} ${deps.searchCountFor(trace) === 1 ? "query" : "queries"}`}`
      : toolRowLabel(trace);
    const kind = artifact ? "artifact" : read ? "read" : search ? "search" : TOOL_KIND[trace.name] || "workspace";
    const openKind = artifact && trace.identifier && presentation.state === "done" ? "artifact"
      : ["spawn_subagent", "get_subagent_output"].includes(trace.name) && trace.child_id ? "agent" : "";
    const openId = openKind === "artifact" ? trace.identifier : openKind === "agent" ? trace.child_id : "";
    const revealed = open;
    let inner;
    const icon = (failed ? deps.STEP_ICONS.error : interrupted ? deps.STEP_ICONS.stop : artifact ? deps.STEP_ICONS.artifact : deps.toolIcon(trace.name, false, false));
    {
      const verbose = Boolean(opts.verbose);
      const fold = trace.name === "run_code" ? deps.consoleCodeFold(trace, presentation, opts.calls || [], live, openMap, index) : deps.consoleFold(trace, presentation, verbose);
      // A truncation notice closes the call's output (or, with none to open,
      // sits under its line); run_code's calls keep theirs in its tree.
      const ownNote = trace.name === "run_code" ? "" : deps.consoleTruncationNote(trace).replace(/<[^>]*>/g, "");
      const noNote = (html) => ownNote ? String(html || "").replace(/<span class="chat-tool-truncated[^"]*">[^<]*<\/span>/g, "") : html;
      // An opened summary line prints a call the way an expanded row reads.
      const preview = verbose ? "" : noNote(fold.preview);
      inner = noNote(verbose ? fold.full || fold.preview : fold.full);
      // A shell row's line says what the command is for; the command itself
      // opens above its output.
      const command = trace.name === "run_terminal_command" && !verbose ? deps.consoleCommandHtml(trace) : "";
      // A running command's output so far is its preview; opened, it follows the command.
      if (command) inner = command + (inner || (running ? fold.openPreview ?? preview : ""));
      const noteLine = ownNote ? `<div class="chat-console-truncnote">${deps.escapeHtml(ownNote)}</div>` : "";
      if (inner && noteLine) inner += noteLine;
      if (opts.part === "body") return inner;
      const expandable = !verbose && Boolean(fold.full || command);
      // A finished write or edit is one line, as in Desktop and Tail:
      // Update(path) +3 −1, Write(path) 1.4 KB. Its diff opens under it.
      // So is any count, measure or state: Models(glm) 15 models. Only output,
      // errors and what a live call is doing go on the line under it.
      const outputs = ["run_code", "run_terminal_command", "get_command_output"].includes(trace.name);
      const beside = !verbose && !running && !failed && !trace.backgroundResult && Boolean(fold.status) && !preview && deps.consoleCallState(trace, presentation) !== "error" &&
        (deps.isState(fold.status) ? trace.name !== "run_code" : !outputs);
      const stat = !beside ? "" : !interrupted && ["search_replace", "write_file"].includes(trace.name) ? deps.consoleFileStatHtml(fold.status) : fold.statusHtml ?? deps.consoleStatusHtml(fold.status);
      const head = deps.toolHeadHtml({
        ...presentation, line: deps.consoleCallHtml(trace, presentation, verbose) + (stat ? `<span class="chat-console-took chat-console-stat"> ${stat}</span>` : ""), title: toolTitle(trace, label), expandable, open: revealed, openKind, openId,
        result: trace.backgroundResult ? resultLabel(trace) : "", contextHost: "",
      });
      const hangOpen = verbose ? Boolean(inner) : revealed && expandable;
      // A collapsed row's output (file bodies, long command output) is most of
      // a long reply's DOM: it is drawn when the row opens (fillLazyBody).
      const body = opts.lazy && !hangOpen && !verbose && trace.name !== "run_code" ? lazyBodyHtml(live) : inner;
      const status = stat || trace.backgroundResult ? "" : fold.status;
      // Opened, a command reads top to bottom: "$ command", its output, then
      // how it ended. The folded line says the last first. Any other call
      // that words its line differently opened keeps it on top.
      const openStatus = fold.openStatus && !verbose && !stat ? fold.openStatusHtml ?? deps.consoleStatusHtml(fold.openStatus) : "";
      const openLine = openStatus ? `<div class="chat-console-result-text is-open-only">${openStatus}</div>` : "";
      // A pending call names its deadline at the end of the line under it
      // ("Waiting for output… (timeout: 2m)"), and that line exists even when
      // the call has nothing else to say yet. A fold that already printed the
      // deadline (the command line under a described shell) is left as it is.
      const timeout = (running) && !verbose && !/\btimeout: [^)]*/.test(`${status} ${preview}`) ? deps.ccTimeoutNote(trace) : "";
      const loneNote = inner ? "" : noteLine;
      const showHang = Boolean(status || preview || inner || timeout || loneNote);
      // A fold with only its hidden body prints one line: the branch glyph
      // and the hang's margins wait for the open.
      const bodyOnly = !status && !preview && !timeout;
      // A non-zero exit Console prints as an error ("Error: Exit code 1")
      // gets the red dot too; exit 1 from grep and friends stays finished.
      // A watch that reached its timeout ended as asked: a stop, not a failure.
      // Started background work whose ending a later row reports reads neutral.
      const dotState = deps.consoleCallState(trace, presentation);
      return (
        `<li class="chat-step is-console-call is-${kind} is-${dotState}${hangOpen || verbose ? " is-console-expanded" : ""}${verbose ? " is-console-verbose" : ""}" data-execution="${deps.escapeHtml(deps.executionIdentity(trace))}" data-tool="${deps.escapeHtml(trace.name)}" data-state="${presentation.state}" data-step="${deps.escapeHtml(index)}">` +
        `<span class="chat-step-node" aria-hidden="true">${icon}</span>` +
        `<div class="chat-step-main">${head}` +
        (showHang
          ? `<div class="chat-step-reveal is-open">` +
            `<div class="chat-step-reveal-inner">` +
            `<div class="chat-console-hang${running ? " is-running" : ""}${dotState === "error" ? " is-error" : ""}${fold.keep ? " is-kept" : ""}${bodyOnly ? " is-body-only" : ""}${hangOpen ? " is-expanded" : ""}">` +
            `<span class="chat-console-branch" aria-hidden="true">└</span>` +
            `<div class="chat-console-hang-body">` +
            (status || timeout ? `<span class="chat-console-result-text${openStatus || fold.errorDetail ? " is-folded-only" : ""}">${fold.statusHtml ?? deps.consoleStatusHtml(status)}${status && timeout ? " " : ""}${timeout ? `<span class="chat-console-timeout">${deps.escapeHtml(timeout)}</span>` : ""}</span>` : "") +
            (command ? "" : openLine) +
            loneNote +
            (preview ? `<div class="chat-console-preview">${preview}</div>` : "") +
            (inner ? `<div class="chat-console-full">${body}</div>` : "") +
            (command ? openLine : "") +
            `</div></div></div></div>`
          : "") +
        `</div></li>`
      );
    }

  }

// Where a collapsed row's output goes: an empty template, filled from the
// call itself when the row opens. The call is found again by the row's key in
// its reply, so nothing is held for rows that never open.
function lazyBodyHtml(live) {
    return `<template data-lazy-body${live ? " data-live" : ""}></template>`;
  }

function fillLazyBody(li) {
    const slot = [...li.querySelectorAll("template[data-lazy-body]")].find((el) => el.closest("[data-step]") === li);
    if (!slot) return;
    const msg = li.closest(".chat-turn")?._message;
    const tools = Array.isArray(msg?.tools) ? msg.tools : [];
    const index = tools.findIndex((trace, i) => trace && deps.toolKey(trace, i) === li.dataset.step);
    if (index < 0) return;
    const body = document.createElement("template");
    // A summary line's opened call is a row of its tree (tool-results.js).
    body.innerHTML = li.classList.contains("chat-console-codecall")
      ? deps.consoleTreeCallHtml(tools[index], li.dataset.step, "live" in slot.dataset, true, { part: "body" })
      : toolStepHtml(tools[index], li.dataset.step, "live" in slot.dataset, true, msg.stepOpen, { part: "body" });
    slot.replaceWith(body.content);
  }

const TOOL_KIND = {
    read_file: "file",
    list_dir: "list",
    grep: "grep",
    glob: "glob",
    write_file: "write",
    search_replace: "edit",
    copy_file: "write",
    run_terminal_command: "shell",
    get_command_output: "shell",
    monitor: "watch",
    search_tools: "tools",
    load_skill: "skill",
    spawn_subagent: "agent",
    get_subagent_output: "agent",
    kill_subagent: "agent",
    list_subagents: "agent",
    search_models: "search",
    read_transcript: "read",
  };

  return { toolImage, toolImageInfo, toolImageHtml, toolDetailHtml, detailSectionHtml, toolRowLabel, toolStepHtml, fillLazyBody, TOOL_KIND };
}
