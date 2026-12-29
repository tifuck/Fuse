import { agentReportSummary } from '../chat/agents/activity.js';

// The name toggles the inline report. Only Open navigates to the child.
export function reportParts(trace, label, { agentsRows, escapeHtml }) {
  if (!trace.child_id) return { open: '', counts: '' };
  const id = escapeHtml(trace.child_id);
  const open = `<button type="button" class="chat-step-open" data-open-agent="${id}" aria-label="Open subagent ${escapeHtml(label)}">Open&nbsp;↗</button>`;
  if (trace.state === 'running') return { open, counts: '' };
  const row = agentsRows.find(item => String(item.id) === trace.child_id);
  const summary = agentReportSummary(row, trace.generation);
  const counts = `<div class="chat-report-counts"><span aria-hidden="true">└</span>` +
    `<span data-agent-counts="${id}" data-generation="${escapeHtml(trace.generation || '')}">${escapeHtml(summary)}</span></div>`;
  return { open, counts };
}
