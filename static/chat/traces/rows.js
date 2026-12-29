import { deliveryTraces, executionIdentity, executionPending, toolBackground, waitResult } from './semantics.js';

// A launch and its result occupy different places in the timeline. A launch
// only says it started if another row actually reports how the job ended.
function reportedJobs(messages) {
  const ids = new Set();
  const delivered = (trace) => {
    if (trace?.backgroundResult && !trace.agentReport && trace.status !== 'running') ids.add(executionIdentity(trace));
  };
  for (const msg of messages) {
    for (const trace of msg.autoSteps || []) delivered(trace);
    for (const part of msg.segments || []) {
      if (part?.type === 'delivery') deliveryTraces(part.text).forEach(delivered);
    }
    for (const trace of msg.tools || []) {
      if (trace?.name === 'kill_command' || (trace?.name === 'get_command_output' && waitResult(trace))) ids.add(executionIdentity(trace));
    }
  }
  return ids;
}

// Presentation only: polling, the live status line and storage keep the real
// traces. One pass over the chat serves all the launches in a paint.
export function createRowEntry(deps) {
  let reported = null;
  return ({ trace, index }, segmentIndex) => {
    const result = waitResult(trace);
    if (result && !trace.parent) return { type: 'delivery', segmentIndex, result };
    if (result?.agentReport) trace = { ...result, name: trace.name };
    const launch = trace.name === 'monitor' || (['run_terminal_command', 'run_code'].includes(trace.name) && toolBackground(trace));
    if (launch && !trace.backgroundResult && executionIdentity(trace) && !executionPending(trace) && !deps.toolPresentation(trace, true).running) {
      if (!reported) {
        const agent = deps.agentRun;
        reported = reportedJobs(agent ? [...deps.messages, ...(agent.messages || []), agent.message || {}] : deps.messages);
        queueMicrotask(() => { reported = null; });
      }
      if (reported.has(executionIdentity(trace))) {
        trace = { ...trace, startedOnly: true, status: 'done', state: 'completed', exit_code: null, error: '' };
      }
    }
    return { type: 'tool', segmentIndex, trace, index };
  };
}
