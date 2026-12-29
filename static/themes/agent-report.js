import { agentReportSummary } from '../chat/agents/activity.js';
import { resultLabel } from '../chat/traces/semantics.js';

export function openAgentHtml(id, escapeHtml, label = '') {
  const target = label ? ` ${escapeHtml(label)}` : '';
  return `<button type="button" class="chat-step-open" data-open-agent="${escapeHtml(id)}" aria-label="Open subagent${target}">Open&nbsp;↗</button>`;
}

// The name toggles the inline report. Only Open navigates to the child.
export function reportParts(trace, label, { agentsRows, escapeHtml }) {
  if (!trace.child_id) return { open: '', counts: '' };
  const id = escapeHtml(trace.child_id);
  const open = openAgentHtml(trace.child_id, escapeHtml, label);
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
