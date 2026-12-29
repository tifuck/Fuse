// A trace title, never a preview of its output. Older snapshots have only
// recent calls; a live tick can name a call before its result arrives.
const ACTIONS = {
  read_file: 'Read', list_dir: 'List', write_file: 'Write', search_replace: 'Update', copy_file: 'Copy',
  grep: 'Search for', glob: 'Find', web_search: 'Search the web', fetch_url: 'Fetch page',
  run_terminal_command: 'Run command', run_code: 'Run script', monitor: 'Monitor',
  get_command_output: 'Await command', kill_command: 'Stop command', spawn_subagent: 'Start subagent',
  get_subagent_output: 'Await subagent', kill_subagent: 'Stop subagent', list_subagents: 'List subagents',
  load_skill: 'Load skill', search_tools: 'Find tools', search_models: 'Find models',
};
const flat = value => typeof value === 'string' ? value.replace(/\s+/g, ' ').trim() : '';

export function agentLastCall(recent) {
  const call = Array.isArray(recent) && recent.findLast(item => item?.name && item.name !== 'todo_write' && item.kind !== 'not_run');
  if (!call) return '';
  const description = flat(call.description);
  if (description) return description;
  const name = flat(call.name);
  const verb = Object.hasOwn(ACTIONS, name) ? ACTIONS[name] : name.replaceAll('_', ' ').replace(/^./, c => c.toUpperCase());
  const file = flat(call.path).split(/[\\/]/).filter(Boolean).at(-1);
  const subject = flat(call.pattern) || flat(call.query) || file || flat(call.title);
  return subject ? `${verb} ${subject}` : verb;
}

// A child id survives resumption. A report's generation belongs to just
// one leg; never substitute the running or next leg's counts for it.
export function agentReportSummary(row, generation = '') {
  if (!row) return '';
  const current = (row.delivery_generation || '') === generation;
  if (current && ['running', 'queued'].includes(row.status)) return '';
  const counts = current ? row.tool_counts : row.prior_counts?.[generation];
  if (!counts || typeof counts !== 'object') return '';
  const summary = agentActivitySummary({ tool_counts: counts });
  if (summary) return summary;
  const n = Number(counts.run_code);
  return n > 0 ? `Ran ${countLabel(n, 'script')}` : 'No tool calls';
}

const AGENT_ACTIVITY_LABELS = {
  run_terminal_command: "shell",
  get_command_output: "job",
  kill_command: "kill",
  monitor: "watch",
  kill_subagent: "kill",
  web_search: "search",
  fetch_url: "fetch",
  read_file: "file",
  list_dir: "dir",
  write_file: "write",
  copy_file: "copy",
  search_replace: "edit",
  grep: "grep",
  glob: "glob",
  spawn_subagent: "agent",
  get_subagent_output: "wait",
  list_subagents: "agent list",
  search_models: "model search",
  load_skill: "skill",
  remember: "memory",
  recall: "memory",
  forget: "memory",
  create_artifact: "artifact",
  update_artifact: "artifact",
  edit_artifact: "artifact",
  read_artifact: "artifact",
  search_tools: "tool",
  read_transcript: "transcript",
  run_code: "snippet",
  read_result: "result",
};

// "2 files", "3 searches", "1 memory": an already plural label stays.
function countLabel(n, label) {
  if (Number(n) === 1 || label.endsWith("s")) return `${n} ${label}`;
  if (/(ch|sh|x)$/.test(label)) return `${n} ${label}es`;
  if (/[^aeiou]y$/.test(label)) return `${n} ${label.slice(0, -1)}ies`;
  return `${n} ${label}s`;
}

// "Ran 3 shells, 1 fetch": count the calls inside run_code, not the wrapper
// or updates to the subagent's todo list.
export function agentActivitySummary(row) {
  const counts = new Map();
  Object.entries(row.tool_counts && typeof row.tool_counts === "object" ? row.tool_counts : {}).forEach(([name, n]) => {
    if (name === "run_code" || name === "todo_write" || !(Number(n) > 0)) return;
    const label = Object.hasOwn(AGENT_ACTIVITY_LABELS, name) ? AGENT_ACTIVITY_LABELS[name] : name.replaceAll("_", " ");
    counts.set(label, (counts.get(label) || 0) + Number(n));
  });
  const text = [...counts].map(([label, n]) => countLabel(n, label)).join(", ");
  return text ? `Ran ${text}` : "";
}
