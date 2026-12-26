// Background jobs list and refresh.
import { S } from '../state.js';
import { patchHtml } from '../composer/marks.js';

let jobsRendered = "";

let jobsThread = "";

// The one read of the commands in flight (jobsRead): refreshJobs's own, or
// the agents read that carries them.
let jobsRequest = null;

let jobsRefreshAgain = false;

// When this view's commands were last read; chat.js's poll skips a read
// that one just made (agents/view.js reads them with the subagents).
let jobsReadAt = { tid: "", gen: 0, epoch: 0, at: 0 };
const JOBS_FRESH_MS = 2500;
const JOBS_QUIET_MS = 3000;
const JOBS_STALE_MS = 12000;

function lastJobsRead() {
  return jobsReadAt.tid === S.currentId && jobsReadAt.gen === S.generation && jobsReadAt.epoch === S.syncEpoch ? jobsReadAt.at : 0;
}

function jobElapsedMs(job, nowMs) {
  const started = Number(job && job.started_ms);
  if (Number.isFinite(started) && started > 0) return Math.max(0, nowMs - started);
  return Math.max(0, Number(job && job.elapsed_ms) || 0);
}

export function createJobs(ctx) {
  const { live, net, sidebar, sync, traces, transcript, ui } = ctx;
    function jobDetail(job, open) {
    const tpl = document.createElement("template");
    tpl.innerHTML = ui.jobDetailHtml(job).trim();
    const details = tpl.content.firstElementChild;
    details.dataset.outputChars = String(job.output_chars ?? "");
    details.classList.toggle("is-open", open);
    return details;
  }

  // A job's detail is its row's next sibling in the list (the row is one
  // fixed-height line, so nothing may open inside it).
  const jobRow = (id) => S.jobsListEl?.querySelector(`[data-job-row="${CSS.escape(id)}"]`);
  const jobDetailEl = (id) => S.jobsListEl?.querySelector(`[data-job-detail="${CSS.escape(id)}"]`);

    async function onJobsClick(event) {
    const output = event.target.closest("[data-show-job]");
    if (output) {
      const id = output.dataset.showJob;
      // The strip lists the commands of the transcript on screen: a
      // subagent's live in its transcript, the main agent's in the thread.
      const inAgent = Boolean(S.agentsOpen && S.agentViewId);
      const find = () => (inAgent ? S.agentBodyEl : S.log)?.querySelector(`[data-execution="${CSS.escape(id)}"]`);
      let row = find();
      if (!row && !inAgent) {
        // The reply that ran it may be a shell (older history, or one
        // scrolled far past): draw it, then look again.
        const source = () => S.messages.find((item) => item.role === "assistant" && item.tools?.some((trace) => String(traces.executionIdentity(trace)) === id));
        if (S.historyStart && !await sidebar.loadHistoryUntil(source)) return;
        const msg = source();
        if (msg && transcript.revealMessage(msg.id)) row = find();
      }
      if (row && inAgent) {
        transcript.pauseAgentFollow();
        transcript.revealToolRow(row);
        setTimeout(() => { if (row.isConnected) { row.scrollIntoView({ block: "center", behavior: S.reduceMotion.matches ? "auto" : "smooth" }); row.classList.add("is-work-highlight"); setTimeout(() => row.classList.remove("is-work-highlight"), 1800); } }, S.reduceMotion.matches ? 0 : 230);
      } else if (row) {
        transcript.pauseThreadFollow();
        transcript.revealToolRow(row);
        setTimeout(() => { if (row.isConnected) { row.scrollIntoView({ block: "center", behavior: S.reduceMotion.matches ? "auto" : "smooth" }); row.classList.add("is-work-highlight"); setTimeout(() => row.classList.remove("is-work-highlight"), 1800); } }, S.reduceMotion.matches ? 0 : 230);
      } else {
        const job = S.jobsRows.find(job => String(job.command_id || job.id) === id);
        const row = jobRow(id);
        if (job && row) {
          let details = jobDetailEl(id);
          if (!details) row.after(details = jobDetail(job, false));
          transcript.setToolReveal(details, !details.classList.contains("is-open") || details.classList.contains("is-closing"));
        }
      }
      return;
    }
    const button = event.target.closest("[data-kill-job]");
    if (!button || !S.currentId) return;
    const tid = S.currentId;
    button.disabled = true;
    try {
      await net.api("/chat/threads/" + encodeURIComponent(tid) + "/jobs/" + encodeURIComponent(button.dataset.killJob) + "/kill", { method: "POST", body: "{}" });
      if (tid === S.currentId) await refreshJobs({ force: true });
    } catch (error) {
      button.disabled = false;
      sync.showFailure("Could not stop background command", error);
    }
  }

    // Each transcript's pinned strip contains only its owner's commands.
  function jobsFor(agentId) {
    const owner = String(agentId || "");
    return S.jobsRows.filter((job) => String(job.agent_run_id || "") === owner);
  }

    function renderJobsList() {
    if (!S.jobsListEl) return;
    const owner = S.agentsOpen ? S.agentViewId : "";
    const rows = jobsFor(owner);
    // A row change (a monitor's event count) must not close an open detail;
    // it reopens built from the current job, so its output counts too.
    const open = new Set([...S.jobsListEl.querySelectorAll("[data-job-detail].is-open:not(.is-closing)")].map((el) => el.dataset.jobDetail));
    const sig = owner + "\u001e" + JSON.stringify(rows.map((job) => [job.id, job.command, job.description, job.host, job.state, job.event_count, job.kind]));
    if (sig !== jobsRendered) {
      jobsRendered = sig;
      S.jobsListEl.hidden = !rows.length;
      S.jobsListEl.innerHTML = rows.map((job) => ui.jobRowHtml(job, Date.now())).join("");
      rows.forEach((job) => {
        const id = String(job.command_id || job.id);
        if (open.has(id)) jobRow(id)?.after(jobDetail(job, true));
      });
      live.syncWorkStrip();
    } else if (open.size) {
      rows.forEach((job) => {
        const id = String(job.command_id || job.id);
        if (!open.has(id)) return;
        const cur = jobDetailEl(id);
        const chars = String(job.output_chars ?? "");
        if (cur && cur.dataset.outputChars !== chars) {
          // In place: an open detail keeps its motion and its output's scroll.
          patchHtml(cur, jobDetail(job, true).innerHTML);
          cur.dataset.outputChars = chars;
        }
      });
    }
    tickJobTimes();
  }

    function tickJobTimes() {
    if (!S.jobsRows.length) return;
    const nowMs = Date.now();
    S.jobsRows.forEach((job) => {
      S.root.querySelectorAll('[data-job-time="' + CSS.escape(String(job.id)) + '"]').forEach((el) => {
        el.textContent = ui.formatActivityClock(Math.round(jobElapsedMs(job, nowMs) / 1000));
      });
    });
  }

    // A read of the commands about to go out (/work): what this view holds
  // of them as its query, and the copy its answer is joined to. Null while
  // one is in flight already, which answers a poll; `force` (a job just
  // changed) reads once more after it.
  function jobsRead(force = false) {
    const tid = S.currentId;
    const gen = S.generation;
    if (jobsRequest?.tid === tid && jobsRequest.gen === gen) {
      if (force) jobsRefreshAgain = true;
      return null;
    }
    if (jobsThread !== tid) {
      jobsThread = tid;
      jobsRefreshAgain = false;
      S.completedJobs.clear();
      S.jobsRows = [];
      renderJobsList();
    }
    // Finished jobs come once; a running job's output comes from where this
    // view's copy ends (output_from) and is joined to it here.
    const priors = new Map(S.jobsRows.map((job) => [String(job.id), job]));
    const known = [...priors.values()].filter((job) => job.output_chars_exact && typeof job.output === "string").map((job) => job.id + ":" + job.output_chars);
    const done = [...S.completedJobs.keys()].slice(-200);
    const query = (known.length ? "&known=" + encodeURIComponent(known.join(",")) : "") + (done.length ? "&done=" + encodeURIComponent(done.join(",")) : "");
    return jobsRequest = { tid, gen, epoch: S.syncEpoch, priors, query: query.slice(1) };
  }

    // The answer to a jobsRead, or null when the request failed.
  function acceptJobs(read, data) {
    try {
      if (!data || read.tid !== S.currentId || read.gen !== S.generation) return;
      S.jobsRows = (Array.isArray(data.jobs) ? data.jobs : []).map((job) => {
        if (job.output_from == null) return job;
        const { output_from: _, ...rest } = job;
        const text = String(read.priors.get(String(job.id))?.output || "") + job.output;
        return { ...rest, output: text.slice(Math.max(0, text.length - Number(job.output_retained_chars))) };
      });
      S.jobsThreadId = read.tid;
      jobsReadAt = { tid: read.tid, gen: read.gen, epoch: read.epoch, at: Date.now() };
      renderJobsList();
      live.syncAgentsUi();
      (Array.isArray(data.recent) ? data.recent : []).forEach((job) => S.completedJobs.set(String(job.id), job));
      const rows = [...S.jobsRows, ...S.completedJobs.values()];
      traces.reconcileBgTraces(rows);
      traces.settleOrphanTraces(["run_terminal_command", "monitor", "run_code"], rows);
      live.leaveFinishedAgent(true);
    } catch {} finally {
      if (jobsRequest === read) {
        jobsRequest = null;
        if (jobsRefreshAgain) {
          jobsRefreshAgain = false;
          if (read.tid === S.currentId && read.gen === S.generation) refreshJobs({ force: true });
        }
      }
    }
  }

  // Foreground output and completion arrive in run.progress. A quiet run,
  // a new socket or a stale read still gets a poll in case a handoff was
  // missed. Once detached, jobs need reads for their output on every tick.
  function pollJobs({ resume = false } = {}) {
    if (document.hidden || !S.currentId) return;
    if (!S.jobsRows.length) {
      // The open strip reads jobs with the agents, too.
      if (S.agentsOpen && S.agentsRows.some((row) => live.agentLive(row.status))) return;
      const now = Date.now();
      const streamed = !resume && S.streaming && net.isLive() && now - S.lastRunReceiptAt < JOBS_QUIET_MS && now - lastJobsRead() < JOBS_STALE_MS;
      if (!(S.agentsOpen && S.agentRun && live.agentLive(S.agentRun.status)) && !traces.hasRunningBgTraces(streamed)) return;
    }
    return refreshJobs({ force: resume });
  }

    // `force`: a read even if one just landed (the caller changed a job).
  async function refreshJobs(opts) {
    if (!S.currentId) {
      S.jobsRows = [];
      renderJobsList();
      return;
    }
    if (!opts?.force && Date.now() - lastJobsRead() < JOBS_FRESH_MS) return;
    const read = jobsRead(Boolean(opts?.force));
    if (!read) return;
    let data = null;
    try {
      data = await net.api("/chat/threads/" + encodeURIComponent(read.tid) + "/work?agents=0" + (read.query && "&" + read.query));
    } catch {}
    acceptJobs(read, data);
  }

  return {
    acceptJobs,
    jobsFor,
    jobsRead,
    onJobsClick,
    pollJobs,
    refreshJobs,
    renderJobsList,
    tickJobTimes,
    jobElapsedMs,
  };
}

export { jobElapsedMs };
