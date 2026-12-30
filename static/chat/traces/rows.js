// What the transcript shows of background work: where each result is drawn, once,
// and what its launch and early waits say by then. Presentation only: polling,
// the live status line and storage keep the real traces.
import { SETTLED_TOOL_STATUS, deliveryTraces, executionIdentity, executionPending, executionState, toolBackground, waitResult } from './semantics.js';

const OUTPUT_FIELDS = ['output', 'output_chars', 'output_chars_exact', 'output_retained_chars', 'output_mode', 'output_start',
  'output_bytes', 'output_truncated', 'truncated'];
const flat = (value) => String(value || '').replace(/\s+/g, ' ').trim();
const isWait = (trace) => ['get_command_output', 'get_subagent_output', 'spawn_subagent'].includes(trace?.name);

// Parsing is kept per object: a streamed frame walks the whole chat again, and
// its settled results have not changed.
const parsedText = new WeakMap();
function deliveredIn(owner, text) {
  const kept = parsedText.get(owner);
  if (kept?.text === text) return kept.traces;
  const traces = deliveryTraces(text);
  parsedText.set(owner, { text, traces });
  return traces;
}

// Traces are changed in place as events arrive: what was read from one holds
// while its fields are the ones it was read with.
const snapshot = (node) => ({ keys: Object.keys(node), values: Object.values(node) });
function unchanged(node, kept) {
  if (!kept) return false;
  const keys = Object.keys(node);
  return kept.keys.length === keys.length && keys.every((key, i) => key === kept.keys[i] && Object.is(node[key], kept.values[i]));
}

const parsedWaits = new WeakMap();
function resultOf(trace) {
  if (!isWait(trace)) return null;
  const kept = parsedWaits.get(trace);
  if (unchanged(trace, kept?.read)) return kept.result;
  const result = waitResult(trace);
  parsedWaits.set(trace, { read: snapshot(trace), result });
  return result;
}

function stepsOf(msg) {
  return msg.autoSteps || (msg.role === 'user' && msg.auto ? deliveredIn(msg, String(msg.content || '')) : []);
}

// What an assistant message draws of its calls, in order: delivery parts and traces.
function nodesOf(msg) {
  const tools = Array.isArray(msg.tools) ? msg.tools.filter(Boolean) : [];
  if (!Array.isArray(msg.segments)) return tools;
  const byId = new Map(tools.map((trace) => [trace.id, trace]));
  return msg.segments.map((part) => part?.type === 'delivery' ? part.text && part : part?.type === 'tool' ? byId.get(part.id) : null).filter(Boolean);
}

function longestOutput(rows) {
  const size = ({ trace }) => typeof trace.output === 'string' && trace.output !== '(no output)' ? trace.output.length : -1;
  return rows.reduce((best, row) => size(row) > size(best) ||
    (size(row) === size(best) && best.trace.output_chars == null && row.trace.output_chars != null) ? row : best).trace;
}

// A settled launch can hold more of the output than its wake. Not one that
// stopped being updated while its command ran on, nor a script's own output.
function launchOutput(rows, launch) {
  const whole = launch?.output && launch.name !== 'run_code' && SETTLED_TOOL_STATUS.has(launch.status) && !executionPending(launch) &&
    !rows.some(({ trace }) => executionPending(trace) || trace.output_chars > launch.output_chars);
  return whole ? [{ trace: launch }] : [];
}

// One result from every copy of it the chat holds: a wake carries a clipped
// output, a join the whole one, the launch the full command.
function richest(rows, launch) {
  const first = rows[0].trace;
  if (rows.length === 1 && !launch) return first;
  const out = { ...first };
  const fill = (from, keys) => keys.forEach((key) => {
    if ((out[key] == null || out[key] === '') && from[key] != null && from[key] !== '') out[key] = from[key];
  });
  const donors = rows.slice(1).map((row) => row.trace);
  if (first.agentReport) {
    for (const trace of donors) {
      if (trace.state === out.state && flat(trace.summary).length > flat(out.summary).length) out.summary = trace.summary;
      fill(trace, ['description', 'generation']);
    }
    if (launch) fill(launch, ['description']);
  } else {
    const best = longestOutput([...rows, ...launchOutput(rows, launch)]);
    if (best !== first) for (const key of OUTPUT_FIELDS) {
      if (key in best) out[key] = best[key];
      else delete out[key];
    }
    // A wake without a command names its job instead.
    const command = (trace) => trace.command && trace.command !== executionIdentity(trace) ? String(trace.command) : '';
    for (const trace of [...donors, ...(launch ? [launch] : [])]) if (command(trace).length > command(out).length) out.command = trace.command;
    for (const trace of donors) {
      if (out.name === 'run_terminal_command') out.name = trace.name;
      fill(trace, ['description', 'host', 'cwd', 'url', 'source', 'exit_code', 'execution_duration_ms', 'latency_ms', 'duration_ms', 'timeout_ms', 'event_count']);
      if (out.status !== 'done') fill(trace, ['error']);
    }
    if (launch) fill(launch, ['description', 'host', 'cwd', 'url']);
  }
  return Object.keys(out).length === Object.keys(first).length && Object.keys(out).every((key) => out[key] === first[key]) ? first : out;
}

// Where a compacted chat's view starts in its messages; -1 when all are shown.
export function visibleStart({ messages, contextCut: cut }) {
  const at = cut ? (messages || []).findIndex((msg) => msg?.id === cut.id) : -1;
  return at < 0 ? -1 : cut.include ? at : at + 1;
}

// One pass over the chat, in the order things happened. `start`: visibleStart.
function buildIndex(messages, start = -1) {
  let at = 0;
  const sites = new Map();     // a drawn trace or delivery part -> { at, rows, read }
  const groups = new Map();    // a completion's key -> every copy of it
  const launches = new Map();
  const jobEnds = new Map();   // job id -> where it was last reported ended
  const jobKills = new Map();
  const agentEnds = new Map();
  const legs = new Map();
  const spawns = new Set();
  const reports = new Map();   // child and leg -> its terminal reports so far
  const named = new Map();     // child and generation -> the key its report got

  // A generation names a leg's report. Older reports have none: they match by
  // the leg they arrived in, what they say and how it ended.
  function agentKey(trace, id) {
    const { state, generation: gen = '' } = trace;
    if (executionPending(trace)) return `agent-run:${id}:${gen}:${flat(trace.summary)}`;
    const leg = legs.get(id) || 0;
    const summary = flat(trace.summary).replace(/…$/, '');
    const seen = reports.get(`${id}:${leg}`) || [];
    reports.set(`${id}:${leg}`, seen);
    const alike = (row, min) => row.state === state && (row.summary === summary ||
      (Math.min(row.summary.length, summary.length) >= min && (row.summary.startsWith(summary) || summary.startsWith(row.summary))));
    const own = `agent:${id}:gen:${gen}`;
    const same = gen
      ? named.has(own) ? { key: named.get(own) } : seen.find((row) => !row.gen && alike(row, 1))
      : seen.findLast((row) => row.gen && alike(row, 1)) || seen.find((row) => alike(row, 200));
    const key = same ? same.key : gen ? own : `agent:${id}:leg:${leg}:${state}:${summary}`;
    if (gen) named.set(own, key);
    if (!same) seen.push({ key, gen, state, summary });
    else if (gen) same.gen = gen;
    return key;
  }

  function complete(trace) {
    const id = String(executionIdentity(trace));
    const ended = trace.backgroundResult && trace.status !== 'running' && !executionPending(trace);
    if (id && ended) (trace.agentReport ? agentEnds : jobEnds).set(id, at);
    const key = !id ? '' : trace.agentReport ? agentKey(trace, id) : ended ? `exec:${id}` : '';
    const group = key && groups.get(key);
    const row = { trace, group: group || { rows: [], launch: launches.get(id) }, first: !group };
    row.group.rows.push(row);
    if (key && !group) groups.set(key, row.group);
    return row;
  }

  function call(trace) {
    const id = String(executionIdentity(trace));
    if (id && trace.name === 'spawn_subagent') {
      const steer = trace.steered || trace.summary === 'Follow-up delivered' || trace.kind === 'steer_failed';
      const refused = ['error', 'failed'].includes(trace.status) && !executionState(trace);
      const once = `${id}:${trace.id || at}`;
      if (!steer && !refused && !spawns.has(once)) {
        spawns.add(once);
        legs.set(id, (legs.get(id) || 0) + 1);
        launches.set(id, trace);
      }
    } else if (id && isLaunch(trace)) launches.set(id, trace);
    else if (id && trace.status === 'done' && trace.name === 'kill_subagent') agentEnds.set(id, at);
    else if (id && trace.status === 'done' && trace.name === 'kill_command' &&
      trace.preview !== 'stop requested' && !/^already /i.test(trace.preview || '')) jobKills.set(id, at);
    const result = resultOf(trace);
    return result ? [complete(result)] : null;
  }

  for (const [i, msg] of messages.entries()) {
    // A result the view no longer shows is no reason to leave out a later copy.
    if (i === start) for (const known of [groups, reports, named]) known.clear();
    if (!msg) continue;
    for (const trace of stepsOf(msg)) {
      at += 1;
      if (!sites.has(trace)) sites.set(trace, { at, rows: [complete(trace)], read: snapshot(trace) });
    }
    for (const node of nodesOf(msg)) {
      at += 1;
      if (sites.has(node)) continue;
      sites.set(node, { at, rows: node.type === 'delivery' ? deliveredIn(node, String(node.text)).map(complete) : call(node), read: snapshot(node) });
    }
  }
  return { sites, jobEnds, jobKills, agentEnds };
}

// One index serves every message of a paint. A subagent's view draws its live
// reply from a message of its own (agents/view.js), so that one takes the place
// of the run's. A message the page does not hold yet is read by itself.
let cached = null;
function indexFor(deps, msg, nodes) {
  const agent = deps.agentRun;
  const live = msg?.id && msg.id === agent?.message_id ? msg : agent?.message;
  const of = [deps.messages, deps.messages?.length, agent, agent?.messages, live, deps.contextCut?.id, Boolean(deps.contextCut?.include)];
  const knows = (index) => nodes.every((node) => unchanged(node, index.sites.get(node)?.read));
  if (cached && of.every((value, i) => value === cached.of[i]) && knows(cached.index)) return cached.index;
  const index = buildIndex([...(deps.messages || []), ...(agent?.messages || []), live], visibleStart(deps));
  if (!cached) queueMicrotask(() => { cached = null; });
  cached = { of, index };
  return knows(index) || !msg ? index : buildIndex([msg]);
}

// The result this row draws; null when the chat already showed it.
function shown(row) {
  if (!row.first) return null;
  row.group.result ||= richest(row.group.rows, row.group.launch);
  const { repeat, ...result } = row.group.result;
  return repeat ? result : row.group.result;
}

function isLaunch(trace) {
  return !trace.backgroundResult && (trace.name === 'monitor' || (['run_terminal_command', 'run_code'].includes(trace.name) && toolBackground(trace)));
}

// A launch only says it started, and an early wait that its agent was still
// running, once a later row tells how the work ended.
function outlook(index, trace) {
  const at = index.sites.get(trace)?.at ?? Infinity;
  const id = String(executionIdentity(trace));
  const later = (ends) => ends.get(id) > at;
  if (trace.name === 'get_subagent_output') {
    const early = trace.status === 'done' && (executionPending(trace) || trace.preview === 'still running');
    return early && later(index.agentEnds) ? 'waitEnded' : '';
  }
  if (!isLaunch(trace)) return '';
  // A stop nobody confirmed stays on the launch: its process may still run.
  if (trace.termination_confirmed === false && ['error', 'failed', 'interrupted', 'cancelled'].includes(trace.status)) return '';
  return later(index.jobEnds) || (trace.termination_confirmed !== false && later(index.jobKills)) ? 'startedOnly' : '';
}

function withOutlook(index, trace) {
  const said = outlook(index, trace);
  if (!said) return trace;
  return said === 'waitEnded' ? { ...trace, waitEnded: true }
    : { ...trace, startedOnly: true, status: 'done', state: 'completed', exit_code: null, error: '' };
}

// A reply's segments as rows, in the order they are drawn:
//   { type: 'tool', segmentIndex, trace, index, promotedCalls? }
//   { type: 'delivery', segmentIndex, result, stepKey }  a wait that got its result
//   { type: 'delivery', segmentIndex, results }          a delivery part; each result has its stepKey
//   { type: part.type, segmentIndex, part }              every other segment, as it was
// A script's waits come out of it: its other calls stay together under it, the
// results follow, and promotedCalls holds the calls taken out.
export function projectAssistantSegments(msg, segments, traces, deps) {
  const byId = new Map(traces.map((trace, index) => [trace?.id, { trace, index }]));
  const parts = segments.map((part, segmentIndex) => ({ part, segmentIndex, found: part?.type === 'tool' ? byId.get(part.id) : null }));
  const index = indexFor(deps, msg, parts.flatMap(({ part, found }) => found ? [found.trace] : part?.type === 'delivery' && part.text ? [part] : []));
  const scripts = new Set(parts.filter(({ found }) => found?.trace.name === 'run_code').map(({ found }) => found.trace.id));
  const inScript = (trace) => Boolean(trace?.parent) && scripts.has(trace.parent);
  const children = new Map();
  for (const entry of parts) {
    if (!inScript(entry.found?.trace)) continue;
    const { parent } = entry.found.trace;
    children.set(parent, [...(children.get(parent) || []), entry]);
  }
  const drawn = new Set();
  const tool = ({ found, segmentIndex }) => ({ type: 'tool', segmentIndex, trace: withOutlook(index, found.trace), index: found.index });
  const completed = ({ found }) => index.sites.get(found.trace)?.rows?.[0];
  const delivery = (entry) => {
    const { trace } = entry.found;
    const row = completed(entry);
    const result = !drawn.has(row) && shown(row);
    drawn.add(row);
    return result ? [{ type: 'delivery', segmentIndex: entry.segmentIndex, result, stepKey: trace.id ? `tool-${trace.id}` : `wake-${msg.id || ''}-d${entry.segmentIndex}-0` }] : [];
  };
  return parts.flatMap((entry) => {
    const { part, segmentIndex, found } = entry;
    if (!part?.type) return [];
    if (part.type === 'delivery') {
      const results = part.text ? projectRows(index, [part], `wake-${msg.id || ''}-d${segmentIndex}`) : [];
      return results.length ? [{ type: 'delivery', segmentIndex, results }] : [];
    }
    if (part.type !== 'tool') return [{ type: part.type, segmentIndex, part }];
    if (!found || inScript(found.trace)) return [];
    if (completed(entry)) return delivery(entry);
    const calls = found.trace.name === 'run_code' ? children.get(found.trace.id) || [] : [];
    const promoted = calls.filter(completed);
    const row = tool(entry);
    if (promoted.length) row.promotedCalls = promoted.map((call) => call.found.trace);
    return [row, ...calls.filter((call) => !completed(call)).map(tool), ...promoted.flatMap(delivery)];
  });
}

function projectRows(index, nodes, prefix) {
  return nodes.flatMap((node) => index.sites.get(node)?.rows || []).flatMap((row, i) => {
    const result = shown(row);
    return result ? [{ ...result, stepKey: `${prefix}-${i}` }] : [];
  });
}

// A wake turn's results without the ones an earlier message showed. Empty: the
// turn has nothing to draw. Each has the stepKey its disclosure is kept under.
export function projectAutoSteps(msg, deps) {
  const steps = stepsOf(msg);
  return steps.length ? projectRows(indexFor(deps, msg, steps), steps, `wake-${msg.id || ''}`) : [];
}

// What the rest of the chat adds to a message's rows. It changes when a later
// turn ends work this message started, or fills in a result it shows.
export function messageProjectionKey(msg, deps) {
  const nodes = [...stepsOf(msg), ...nodesOf(msg)];
  if (!nodes.length) return '';
  const index = indexFor(deps, msg, nodes);
  const added = (row) => {
    const result = shown(row);
    if (!result) return '-';
    return '+' + Object.keys(result).filter((key) => result[key] !== row.trace[key])
      .map((key) => `${key}=${typeof result[key] === 'string' && result[key].length > 80 ? result[key].length : result[key]}`).join(',');
  };
  return nodes.map((node) => {
    const { rows } = index.sites.get(node);
    return rows ? rows.map(added).join('') : outlook(index, node)[0] || '.';
  }).join('|').replace(/^[.|]+$/, '');
}

// One call at a time, results left where they were made.
export function createRowEntry(deps) {
  return ({ trace, index }, segmentIndex) => {
    const result = resultOf(trace);
    if (result && !trace.parent) return { type: 'delivery', segmentIndex, result };
    if (result) return { type: 'tool', segmentIndex, trace: result.agentReport ? { ...result, name: trace.name } : result, index };
    return { type: 'tool', segmentIndex, trace: withOutlook(indexFor(deps, null, [trace]), trace), index };
  };
}
