// A run_code's own error, read from the run's text and drawn into its source. No runtime state; every function is a direct export so the node suites exercise the real code.

// What was thrown and on which line of the script, the lines its trace
// passed through (where it threw first, then each caller), and what else the
// run printed (console output, a hint). Not the notes written for the model,
// nor the list of calls the run's rows already are.
function scriptErrorParts(out, code) {
  const lines = String(out || "").split("\n");
  const at = Math.max(0, lines.findIndex((line) => line.startsWith("Error: ")));
  const first = lines[at].match(/^(?:Error: )?(?:line (\d+): )?([\s\S]*)$/);
  const traced = [];
  let end = at + 1;
  for (; end < lines.length && /^\s+at\s/.test(lines[end]); end += 1) {
    const n = lines[end].match(/\bline (\d+)/);
    if (n) traced.push(Number(n[1]));
  }
  const listed = lines.findIndex((line) => line.startsWith("Calls that finished before the error"));
  const rest = lines.filter((line, i) => (i < at || i >= end) && line !== "No tool calls finished before the error." && !line.startsWith("[Fuse: ") &&
    !(listed >= 0 && (i === listed || (i > listed && line.startsWith("- ") && lines.slice(listed + 1, i).every((l) => l.startsWith("- ")))))).join("\n").trim();
  const source = String(code || "").replace(/\s+$/, "").split("\n");
  const frames = [...new Set([...(first[1] ? [Number(first[1])] : []), ...traced])].filter((n) => source[n - 1] !== undefined);
  return { line: frames[0] || 0, message: first[2].trim(), frames, rest };
}

// Only hand the error to a child that actually explains it. A caught error
// or a non-throwing command can precede a different failure in the script.
function scriptFailure(trace, parts, failedCalls) {
  const out = parts.result.trim();
  const text = /^Error: /m.test(out) ? out : trace.error || out || "run_code failed";
  const error = scriptErrorParts(text, parts.code);
  const message = String(trace.error || error.message).split("\n")[0].replace(/^Error: /, "").replace(/\s+/g, " ");
  const child = failedCalls.some((call) => {
    const reason = String(call.error || call.summary || "").trim().split("\n")[0].replace(/^Error: /, "");
    if (reason && message === reason) return true;
    if (call.name === "run_terminal_command" && /^sh /.test(message)) {
      const exit = message.match(/: exited (-?\d+)\b/);
      return exit ? Number(exit[1]) === call.exit_code : trace.kind === "command_failed" && !/moved to the background/.test(message);
    }
    if (!message.startsWith(`${call.name} `) && !message.startsWith(`${call.name}:`)) return false;
    const subject = call.path || call.url || call.command;
    return (subject && message.startsWith(`${call.name} ${subject}:`)) || (reason && message.includes(`: ${reason}`));
  });
  // A thrown command includes its output again. Keep separate console logs.
  if (child) error.rest = error.rest.match(/(?:^|\n)(\[console\][\s\S]*)/)?.[1] || "";
  return { ...error, child };
}

// A failed script's source, numbered, with what was thrown under the line
// that threw it and a note under each line its trace passed through. An error
// that names no line of the script closes the listing instead.
// shortcut: each line is highlighted alone, so a token that spans lines (a
// template literal) loses its colour past its first line; a long script is
// drawn plain.
function scriptErrorCodeHtml(code, error, { escapeHtml, highlightCode }) {
  const source = String(code || "").replace(/\s+$/, "").split("\n");
  const width = String(source.length).length;
  const passed = new Set(error.frames);
  const row = (n, cls, body) => `<div class="chat-console-nline is-ctx${cls}"><span class="chat-console-n">${String(n).padStart(width, " ")}</span>` +
    `<span class="chat-console-mark"> </span><span class="chat-console-nbody">${body}</span></div>`;
  const note = (text, cls = "") => row("", ` is-errnote${cls}`, escapeHtml(text));
  const rows = source.map((text, i) => {
    const n = i + 1;
    const body = (source.length <= 400 ? highlightCode("javascript", text) : escapeHtml(text)) || " ";
    return row(n, passed.has(n) ? " is-errline" : "", body) + (n === error.line ? note(error.message) : passed.has(n) ? note("called from here", " is-quiet") : "");
  });
  // The outer block is what a script's source is drawn in, so its colours apply here too.
  return `<div class="chat-console-out is-code"><div class="chat-console-lines is-diff is-errsrc">${rows.join("")}${error.line ? "" : note(error.message)}</div></div>`;
}

// The script's logs belong inside its source disclosure even when a child
// owns the error. Older rows without source can still open to the logs alone.
function scriptSourceHtml(code, failure, deps, truncationNote) {
  if (!code && !failure?.child) return "";
  const own = failure && !failure.child;
  const source = own ? scriptErrorCodeHtml(code, failure, deps)
    : code ? `<pre class="chat-console-out is-code"><code>${deps.highlightCode("javascript", code)}</code></pre>` : "";
  const rest = failure?.rest ? `<pre class="chat-console-out is-stdout">${deps.escapeHtml(failure.rest)}</pre>` : "";
  return source + rest + (own || rest ? truncationNote() : "");
}

export { scriptErrorCodeHtml, scriptErrorParts, scriptFailure, scriptSourceHtml };
