import { agentReportSummary } from '../chat/agents/activity.js';
import { executionIdentity, resultError, resultLabel, toolTitle } from '../chat/traces/semantics.js';

export function openAgentHtml(id, escapeHtml, label = '', glyph = '↗') {
  const target = label ? ` ${escapeHtml(label)}` : '';
  return `<button type="button" class="chat-step-open" data-open-agent="${escapeHtml(id)}" aria-label="Open subagent${target}">Open&nbsp;${escapeHtml(glyph)}</button>`;
}

// Open and the tally beside an agent's result. Only Open leads to its report.
export function reportParts(trace, label, { agentsRows, escapeHtml }) {
  if (!trace.child_id) return { open: '', counts: '' };
  const id = escapeHtml(trace.child_id);
  const open = openAgentHtml(trace.child_id, escapeHtml, label, '›');
  if (trace.state === 'running') return { open, counts: '' };
  const row = agentsRows.find(item => String(item.id) === String(trace.child_id));
  const summary = agentReportSummary(row, trace.generation);
  const counts = `<div class="chat-report-counts"><span aria-hidden="true">└</span>` +
    `<span data-agent-counts="${id}" data-generation="${escapeHtml(trace.generation || '')}">${escapeHtml(summary)}</span></div>`;
  return { open, counts };
}

// Script-owned joins stay in the script tree, with the same two separate
// controls as a standalone result. Neither the status nor the tally toggles it.
export function nestedResultHtml(row, branch, openMap, deps) {
  const { result, key, state, title, head, body } = row;
  const { escapeHtml } = deps;
  const report = result.agentReport ? reportParts(result, title, deps) : null;
  const attr = report ? 'data-agent-report' : 'data-execution';
  const expanded = Boolean(body) && deps.stepOpenAt(openMap, key);
  const label = `<span class="chat-console-branch" aria-hidden="true">${branch}</span><span class="chat-console-codeline">${head}</span>`;
  const toggle = body
    ? `<button type="button" class="chat-step-toggle" data-step-toggle aria-expanded="${expanded}" title="${escapeHtml(title)}">${label}</button>`
    : `<span class="chat-step-toggle">${label}</span>`;
  const reveal = body ? `<div class="chat-step-reveal${expanded ? ' is-open' : ''}"><div class="chat-step-reveal-inner">${body}</div></div>` : '';
  return `<div class="chat-console-codecall is-result is-${state}" data-tool="${escapeHtml(result.name)}" data-step="${escapeHtml(key)}" ${attr}="${escapeHtml(deps.executionIdentity(result))}">` +
    `<div class="chat-step-main"><div class="chat-step-head">${toggle}<span class="chat-report-state chat-state">${resultLabel(result)}</span>${report?.open || ''}</div>` +
    `${report?.counts || ''}${reveal}</div></div>`;
}

const flatten = (text) => String(text || '').replace(/\s+/g, ' ').trim();
const stripLeadingRunCode = (text) => text.replace(/^run_code:\s*/, '');
const STATE_TONES = { resumed: 'plain', stopped: 'stopped', done: 'done', finished: 'done' };

function completionLineHtml(kind, subject, label, tone, escapeHtml) {
  return `<span class="chat-completion-kind">${kind}</span> ` +
    `<span class="chat-completion-quote">“<span class="chat-completion-title">${escapeHtml(subject)}</span>”</span> ` +
    `<span class="chat-completion-state is-${tone}">${escapeHtml(label)}</span>`;
}

function agentCompletionRowHtml(trace, key, deps) {
  const { escapeHtml, ccFlat = flatten } = deps;
  const subject = ccFlat(trace.description) || deps.agentSubject?.(trace) || 'subagent';
  const label = resultLabel(trace);
  const tone = STATE_TONES[label] || 'failed';
  const { open, counts } = reportParts(trace, subject, deps);
  return `<li class="chat-step is-completion-row is-agent-completion is-${tone}" data-agent-report="${escapeHtml(trace.child_id || '')}" data-step="${escapeHtml(key)}">` +
    `<div class="chat-step-main"><div class="chat-step-head"><span class="chat-completion-line" title="${escapeHtml(subject)}">` +
    `${completionLineHtml('Agent', subject, label, tone, escapeHtml)}</span>${open}</div>${counts}</div></li>`;
}

// What a command's row opens to: the command, its output, then an error the
// output does not already show and how much of the output was kept.
function commandBodyHtml(trace, command, deps) {
  const { escapeHtml, renderAnsi = escapeHtml, cleanToolOutput = (_trace, text) => text } = deps;
  const own = typeof trace.output === 'string';
  const raw = cleanToolOutput(trace, own ? trace.output : String(trace.summary || trace.preview || '')).trimEnd();
  // Without an output, an older wake holds its state or error in its place.
  const output = raw.trim() === '(no output)' || (!own && [trace.state, trace.error].includes(raw.trim())) ? '' : raw;
  const error = resultError(trace, output);
  const lines = command ? command.split('\n').map((line, i) =>
    `<div class="chat-console-cmdline"><span class="chat-console-cmdpr" aria-hidden="true">${i ? '' : '$'}</span>${escapeHtml(line) || ' '}</div>`).join('') : '';
  return (lines ? `<div class="chat-console-cmd">${lines}</div>` : '') +
    (output ? `<pre class="chat-console-out is-stdout">${renderAnsi(output)}</pre>` : '') +
    (error ? `<div class="chat-console-lines is-error">${escapeHtml(error)}</div>` : '') +
    (deps.consoleTruncationNote?.(trace) || '');
}

function commandCompletionRowHtml(trace, key, expanded, deps) {
  const { escapeHtml, ccFlat = flatten, displayCommand = (item) => String(item.command || '').trim() } = deps;
  const id = executionIdentity(trace);
  // An older wake without a command names its job in its place.
  const command = trace.command && trace.command !== id ? displayCommand(trace) : '';
  const subject = ccFlat(trace.description) || stripLeadingRunCode(ccFlat(command)) || ccFlat(trace.url) || (trace.name === 'monitor' ? 'monitor' : 'command');
  const title = escapeHtml(toolTitle(command && trace.name !== 'run_code' ? trace : { ...trace, command: '' }, subject));
  const label = resultLabel(trace);
  const tone = STATE_TONES[label] || 'failed';
  const body = deps.completionBodyHtml ? deps.completionBodyHtml(trace) : commandBodyHtml(trace, trace.name === 'run_terminal_command' ? command : '', deps);
  const open = Boolean(body && expanded);
  const line = completionLineHtml('Background command', subject, label, tone, escapeHtml);
  const head = body
    ? `<button type="button" class="chat-step-toggle chat-completion-line" data-step-toggle aria-expanded="${open}" title="${title}">${line}<span class="chat-completion-chev" aria-hidden="true">›</span></button>`
    : `<span class="chat-completion-line" title="${title}">${line}</span>`;
  const reveal = body ? `<div class="chat-step-reveal${open ? ' is-open' : ''}"><div class="chat-step-reveal-inner">${body}</div></div>` : '';
  return `<li class="chat-step is-completion-row is-command-completion is-${tone}${open ? ' is-open' : ''}" data-execution="${escapeHtml(id)}" data-tool="${escapeHtml(trace.name)}" data-step="${escapeHtml(key)}">` +
    `<div class="chat-step-main"><div class="chat-step-head">${head}</div>${reveal}</div></li>`;
}

// How background work ended, the same row in every view. '' for a trace that
// is not a completion (a monitor's live event has a row of its own).
export function completionRowHtml(trace, key, expanded, deps) {
  if (trace.agentReport) return agentCompletionRowHtml(trace, key, deps);
  if (!trace.backgroundResult || (trace.name === 'monitor' && trace.status === 'running')) return '';
  return commandCompletionRowHtml(trace, key, expanded, deps);
}
