// Artifact pane: the page beside the chat. Opens it, versions with notes,
// source and diffs, the /artifacts list, sharing, live updates, the page
// bridge (errors, links, copy, send to chat) and when it opens by itself.
import { S } from './state.js';
import { createChoices } from './choices.js';
import { createMediaCheck } from './images-core.js';
import { escapeHtml, sep } from './core.js';
import { returnFocus } from './overlays.js';

const NAMES = new Set(["create_artifact", "update_artifact", "read_artifact", "edit_artifact"]);
const WRITES = new Set(["create_artifact", "update_artifact", "edit_artifact"]);
const AUTO_KEY = "fuse.artifact.autoOpen";
const WIDTH_KEY = "fuse.artifact.width";
const POLL_MS = 8000;
// An inline artifact's frame: as tall as its page says, within these.
const INLINE_MIN = 48;
const INLINE_MAX = 640;
const GLYPH = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><rect x="2.8" y="3.6" width="10.4" height="8.8" rx="1.4" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M5 9.1l1.6-1.9 1.5 1.6 2.1-2.6 2.1 2.9" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>';

function artifactContentUrl(id, version, inline = false) {
  const params = new URLSearchParams();
  if (version) params.set("v", version);
  const theme = window.FuseChatAppearance?.artifactTheme;
  if (theme) params.set("theme", theme);
  // The chat's view, so a kit page (choices) draws its controls like the view's.
  const view = document.documentElement.dataset.chatView;
  if (view) params.set("view", view);
  if (inline) {
    // The chat's reading font and text size, so the page matches the reply.
    params.set("inline", "1");
    const font = window.FuseChatAppearance?.artifactFont;
    if (font) params.set("font", font);
    const scale = window.FuseChatAppearance?.size;
    if (scale) params.set("scale", scale);
  }
  const query = params.toString();
  return "/a/" + encodeURIComponent(id) + "/content" + (query ? "?" + query : "");
}

// An identifier, or the one in an /a/<id> link (models pass either).
function normalizeId(raw) {
  const text = String(raw || "").trim();
  if (/^[A-Za-z0-9_-]{1,64}$/.test(text)) return text;
  const match = text.match(/(?:^|\/)a\/([A-Za-z0-9_-]{8,64})(?=$|[/?#])/);
  return match ? match[1] : "";
}

function isInline(trace) {
  return Boolean(trace) && trace.display === "inline";
}

function autoOpenOn() {
  try { return localStorage.getItem(AUTO_KEY) !== "0"; } catch (_) { return true; }
}

function sizeLabel(chars) {
  const n = Number(chars) || 0;
  if (n < 1000) return `${n} chars`;
  const k = Math.round(n / 100) / 10;
  return `${k >= 10 ? Math.round(n / 1000) : k.toFixed(1)}k chars`;
}

function absolute(url) {
  try { return new URL(url, location.origin).href; } catch (_) { return url; }
}

export function createArtifacts(ctx) {
  const { net, overlays, panels, picker, sidebar } = ctx;
  const panel = S.artifactPanel;
  const q = (sel) => (panel ? panel.querySelector(sel) : null);
  const el = {
    listToggle: q("[data-artifact-list-toggle]"),
    list: q("[data-artifact-list]"),
    reload: q("[data-artifact-reload]"),
    menuToggle: q("[data-artifact-menu-toggle]"),
    menu: q("[data-artifact-menu]"),
    expand: q("[data-artifact-expand]"),
    alert: q("[data-artifact-alert]"),
    alertText: q("[data-artifact-alert-text]"),
    fix: q("[data-artifact-fix]"),
    alertClose: q("[data-artifact-alert-close]"),
    resize: q("[data-artifact-resize]"),
    auto: q("[data-artifact-autoopen]"),
    toggleLabel: S.artifactToggle ? S.artifactToggle.querySelector("span") : null,
  };
  const MUTATING_ACTS = new Set(["share", "pin", "rotate", "revert"]);
  const busyActs = new Set();
  // The artifact write in flight: "writing" while its arguments stream,
  // "saving" once the call runs. Drives the toggle and pane status.
  let activity = null;
  let activityTimer = 0;
  let fixError = null;
  let pollTimer = 0;
  let metaTag = "";
  // The artifact whose latest version is being asked for.
  let resolving = "";
  let freshTimer = 0;
  let listItems = null;
  const scrolls = new Map();
  // Chats whose pane is open, so coming back to one opens it again.
  const openIn = new Set();
  // A chat was just opened and the pane is to show its latest artifact.
  let follow = false;
  // Each inline artifact's last reported height, so a repaint starts there.
  const inlineHeights = new Map();

  function showFailure(title, error) {
    if (ctx.sync && ctx.sync.showFailure) ctx.sync.showFailure(title, error);
  }

  function hint(text) {
    if (picker && picker.setHint) picker.setHint(text);
  }

  const choices = createChoices({ net, avatar: ctx.avatar, hint, showFailure, saveBackdrop, shows: frameShows, upsertLocal: (thread) => sidebar.upsertLocal(thread), acceptProjects: (list) => sidebar.acceptProjects(list) });

  function artifactCalls(messages = S.messages) {
    const out = [];
    (messages || []).forEach((msg) => {
      (msg.tools || []).forEach((trace) => { if (NAMES.has(trace.name)) out.push(trace); });
    });
    return out;
  }

  function artifactsInThread() {
    // A deleted or archived artifact is a record in the transcript, not
    // one the pane can show, count or restore.
    return artifactCalls(S.historyMedia?.length ? S.historyMedia.concat(S.messages) : S.messages).filter((trace) => normalizeId(trace.identifier) && trace.status !== "error" && !trace.artifact_gone);
  }

  function latestArtifact() {
    const all = artifactsInThread();
    return all.length ? all[all.length - 1] : null;
  }

  // One entry per artifact, the latest trace of each, oldest first.
  function distinctArtifacts(list = artifactsInThread()) {
    const seen = new Map();
    list.forEach((trace) => {
      const id = normalizeId(trace.identifier);
      seen.delete(id);
      seen.set(id, trace);
    });
    return [...seen.values()];
  }

  // The artifacts of the transcript on screen, for the header's button: an
  // open subagent's own (its earlier legs, then its live one), or main's and
  // every subagent's (their rows list them: app/chat_run_state.py).
  function screenArtifacts() {
    const usable = (trace) => trace && NAMES.has(trace.name) && normalizeId(trace.identifier) && trace.status !== "error" && !trace.artifact_gone;
    if (S.root.classList.contains("is-agent-view")) {
      const messages = S.agentRun ? [...(Array.isArray(S.agentRun.messages) ? S.agentRun.messages : []), S.agentMsgState] : [];
      return messages.flatMap((msg) => (msg && msg.tools) || []).filter(usable);
    }
    return [...artifactsInThread(), ...(S.agentsRows || []).flatMap((row) => (Array.isArray(row.artifacts) ? row.artifacts : []).filter(usable))];
  }

  function findTrace(id) {
    for (const msg of S.messages || []) {
      for (const trace of msg.tools || []) if (trace.id === id) return trace;
    }
    return null;
  }

  function seedFrom(trace) {
    return {
      identifier: normalizeId(trace.identifier),
      title: trace.title || "Artifact",
      icon: trace.icon || "",
      visibility: trace.visibility || "",
      version: null,
      url: "/a/" + normalizeId(trace.identifier),
    };
  }

  // A call that ended without a done event reaching the pane (an error, a
  // stop, a reload mid-call) must not leave it on "Building…".
  function settleActivity() {
    if (!activity) return;
    const rec = activity.id ? findTrace(activity.id) : null;
    if (rec ? rec.status === "running" : S.streaming) return;
    finishActivity(rec);
  }

  function finishActivity(rec, { load = true } = {}) {
    const was = activity;
    activity = null;
    clearTimeout(activityTimer);
    const cur = S.currentArtifact;
    if (cur && cur.updating) cur.updating = false;
    const done = rec && rec.status === "done" && normalizeId(rec.identifier);
    if (cur && cur.building) {
      S.currentArtifact = done ? seedFrom(rec) : cur.previous || null;
      if (load && S.currentArtifact) loadFrame(true);
    }
    if (done) return;
    if (rec && rec.status === "error" && S.artifactOpen) {
      showAlert(`Not published: ${rec.error || "the call failed"}`);
    } else if (was && rec && rec.status === "interrupted" && S.artifactOpen) {
      showAlert("Stopped before the artifact was saved.");
    }
  }

  // The reader opened another chat: the pane follows it. Open on that chat's
  // latest artifact when it is open now or was when they left that chat;
  // closed when the chat has none.
  function followThread() {
    follow = !overlays.overlayIsMobile() && (S.artifactOpen || openIn.has(S.currentId));
    activity = null;
    clearTimeout(activityTimer);
    S.currentArtifact = null;
    if (S.artifactOpen && !follow) setArtifactOpen(false);
    if (S.artifactOpen) {
      // The chat they left takes its page with it at once.
      S.artifactMode = "preview";
      unloadFrame();
      hideAlert();
    }
    rememberLatestArtifact();
  }

  // streamed: asked on every frame of a streaming reply. The pane is read
  // again only when something this reads changed: the run, the pane's state
  // or one of the chat's artifact calls.
  const unchanged = createMediaCheck((live) => {
    const shown = S.currentArtifact;
    return JSON.stringify([S.currentId, S.streaming, S.partialTranscript, follow, activity?.id, S.artifactOpen, S.artifactMode,
      shown && [shown.identifier, shown.building, shown.explicit, shown.current, shown.version],
      artifactCalls(live).map((t) => [t.id, t.name, t.status, t.identifier, t.version, t.title, t.icon, t.visibility, t.display, t.artifact_gone])]);
  });

  function rememberLatestArtifact(streamed = false) {
    if (unchanged(S.messages, S.activeRun?.message_id, streamed)) return;
    settleActivity();
    // Inline artifacts show in the reply: the pane never follows them.
    const all = artifactsInThread().filter((trace) => !isInline(trace));
    const last = all.length ? all[all.length - 1] : null;
    if (follow) {
      if (last) {
        follow = false;
        showArtifact(last.identifier, last).catch(() => {});
        return;
      }
      // A long chat paints its newest messages first: its artifacts may
      // arrive with the rest, so the pane waits for them, empty.
      if (S.partialTranscript) {
        syncArtifactUi();
        return;
      }
      follow = false;
    }
    if (!last) {
      // Nothing in this transcript: keep only what the reader opened on
      // purpose (from /artifacts or a link) or a page still being built.
      if ((S.currentArtifact && (S.currentArtifact.building || S.currentArtifact.explicit)) || S.artifactMode === "list") {
        syncArtifactUi();
        return;
      }
      S.currentArtifact = null;
      // Close through setArtifactOpen so the mobile overlay/history entry is
      // dropped too; a bare flag write leaves a Back press that does nothing.
      if (S.artifactOpen) setArtifactOpen(false);
      else syncArtifactUi();
      return;
    }
    // An open pane keeps what the reader picked (an older artifact, a version,
    // one opened from /artifacts, a page being rebuilt).
    const cur = S.currentArtifact;
    if (cur && (cur.building || (S.artifactOpen && cur.identifier))) {
      // A version this chat published can reach the transcript without its
      // live event (a snapshot, a replay, a steered reply): show it now.
      const mark = cur.current ? versionMarks().get(cur.identifier) : null;
      if (mark && mark.version > cur.current) {
        cur.current = mark.version;
        if (!cur.version) showLatest();
        refreshMeta(S.generation, false);
      }
      syncArtifactUi();
      return;
    }
    S.currentArtifact = seedFrom(last);
    syncArtifactUi();
  }

  function statusText() {
    const cur = S.currentArtifact;
    if (activity) {
      const what = activity.title ? `“${activity.title}”` : activity.tool === "create_artifact" ? "a new artifact" : "the artifact";
      const verb = activity.phase === "writing" ? (activity.tool === "create_artifact" ? "Writing" : "Changing") : "Publishing";
      return `${verb} ${what}${activity.chars ? `${sep()}${sizeLabel(activity.chars)}` : ""}…`;
    }
    if (cur && cur.missing) return "Not available";
    return "";
  }

  function versionsOf(cur) {
    const history = (cur && cur.history) || [];
    if (history.length) return history;
    return ((cur && cur.versions) || []).map((version) => ({ version, note: "" }));
  }

  function viewing(cur) {
    return (cur && (cur.version || cur.current)) || null;
  }

  function syncVersionPicker(cur) {
    if (!S.artifactVersionWrap || !S.artifactVersionEl) return;
    const items = versionsOf(cur);
    if (!cur || items.length < 2) {
      S.artifactVersionWrap.hidden = true;
      return;
    }
    S.artifactVersionWrap.hidden = false;
    const latest = items[items.length - 1].version;
    const current = String(cur.version || latest);
    const sig = items.map((item) => `${item.version}:${item.note}`).join("|") + `#${current}#${cur.shared_version || ""}`;
    if (S.artifactVersionEl._sig === sig) return;
    S.artifactVersionEl._sig = sig;
    S.artifactVersionEl.innerHTML = items
      .slice()
      .reverse()
      .map((item) => {
        const tags = [item.version === latest ? "latest" : "", cur.visibility === "public" && item.version === (cur.shared_version || latest) ? "shared" : ""].filter(Boolean);
        // The closed picker is narrow: version and note first, tags last.
        const note = item.note ? `${sep()}${item.note.slice(0, 48)}` : "";
        const label = `v${item.version}${note}${tags.length ? ` (${tags.join(", ")})` : ""}`;
        return `<option value="${escapeHtml(String(item.version))}"${String(item.version) === current ? " selected" : ""}>${escapeHtml(label)}</option>`;
      })
      .join("");
  }

  function syncMenu(cur) {
    if (!el.menu) return;
    const has = Boolean(cur && cur.identifier && !cur.missing);
    const pub = has && cur.visibility === "public";
    const items = versionsOf(cur);
    const at = viewing(cur);
    const latest = items.length ? items[items.length - 1].version : at;
    const show = (act, on, label) => {
      const item = el.menu.querySelector(`[data-artifact-act="${act}"]`);
      if (!item) return;
      if (item.hidden !== !on) item.hidden = !on;
      if (label && item.textContent !== label) item.textContent = label;
    };
    show("share", has, pub ? "Stop sharing" : "Share with a link");
    show("copy-link", has, pub ? "Copy share link" : "Copy link (only you)");
    show("pin", pub && items.length > 1, cur && cur.shared_version ? `Viewers: always the latest (pinned to v${cur.shared_version})` : `Viewers: only v${at}`);
    show("rotate", pub, "Reset share link");
    show("copy-source", has);
    show("download", has);
    show("diff", has && items.length > 1 && at > items[0].version, `Changes from v${(items[items.findIndex((item) => item.version === at) - 1] || {}).version || ""}`);
    show("revert", has && at && latest && at < latest, `Restore v${at} as the latest`);
    if (el.auto) el.auto.checked = autoOpenOn();
    const download = el.menu.querySelector('[data-artifact-act="download"]');
    if (download && has) download.setAttribute("href", `/a/${encodeURIComponent(cur.identifier)}/download${cur.version ? `?v=${cur.version}` : ""}`);
  }

  // Shown while the transcript on screen has an artifact, one is being
  // written, or the pane is open.
  function syncToggle() {
    if (!S.artifactToggle) return;
    const count = distinctArtifacts(screenArtifacts()).length;
    const hide = !(count || activity || S.artifactOpen);
    if (S.artifactToggle.hidden !== hide) S.artifactToggle.hidden = hide;
    FuseChatDOM.setText(S.artifactToggle.querySelector("[data-artifact-count]"), count ? String(count) : "");
    S.artifactToggle.disabled = false;
    S.artifactToggle.setAttribute("aria-expanded", S.artifactOpen ? "true" : "false");
    S.artifactToggle.classList.toggle("is-on", S.artifactOpen);
    S.artifactToggle.classList.toggle("is-busy", Boolean(activity));
    const label = activity ? (activity.phase === "writing" ? "Writing…" : "Publishing…") : count > 1 ? `Artifacts${sep(" ")}${count}` : "Artifacts";
    if (el.toggleLabel && el.toggleLabel.textContent !== label) el.toggleLabel.textContent = label;
    S.artifactToggle.title = "Artifacts (Ctrl+])";
  }

  function syncArtifactUi() {
    const cur = S.currentArtifact;
    // Writes only what changed: a same-value write can still restyle the page.
    const setText = (node, text) => FuseChatDOM.setText(node, text);
    const setHidden = (node, on) => { if (node.hidden !== on) node.hidden = on; };
    if (S.currentId) openIn[S.artifactOpen ? "add" : "delete"](S.currentId);
    if (S.artifactPanel) setHidden(S.artifactPanel, !S.artifactOpen);
    if (S.artifactBackdrop) setHidden(S.artifactBackdrop, !(S.artifactOpen && window.matchMedia("(max-width: 800px)").matches));
    S.root.classList.toggle("is-artifact", S.artifactOpen);
    syncToggle();
    const building = Boolean(cur && cur.building);
    const listing = S.artifactMode === "list";
    const ident = cur && !cur.missing && cur.identifier;
    if (S.artifactTitleEl) setText(S.artifactTitleEl, listing ? "Artifacts" : (cur && cur.title) || "Artifact");
    if (el.listToggle) el.listToggle.setAttribute("aria-expanded", listing ? "true" : "false");
    if (S.artifactStatusEl) {
      const text = statusText();
      setHidden(S.artifactStatusEl, !text);
      setText(S.artifactStatusEl, text);
    }
    if (S.artifactVisibilityEl) {
      // Private is the default; only a shared page is worth a badge.
      const shared = !listing && cur && cur.identifier && cur.visibility === "public";
      setHidden(S.artifactVisibilityEl, !shared);
      setText(S.artifactVisibilityEl, shared ? "shared" : "");
      S.artifactVisibilityEl.classList.toggle("on", Boolean(shared));
    }
    if (S.artifactOpenLink) {
      if (ident && !listing) {
        setHidden(S.artifactOpenLink, false);
        S.artifactOpenLink.href = "/a/" + encodeURIComponent(ident) + (cur.version ? `?v=${cur.version}` : "");
      } else {
        setHidden(S.artifactOpenLink, true);
        S.artifactOpenLink.removeAttribute("href");
      }
    }
    if (S.artifactBuilding) {
      setHidden(S.artifactBuilding, !building || listing);
      if (building) setText(S.artifactBuilding, activity && activity.chars ? `Building the page… ${sizeLabel(activity.chars)}` : "Building the page…");
    }
    if (S.artifactFrame) setHidden(S.artifactFrame, building || listing || S.artifactMode !== "preview" || !ident);
    if (S.artifactSource) setHidden(S.artifactSource, building || listing || S.artifactMode !== "source");
    if (el.list) setHidden(el.list, !listing);
    S.artifactModeBtns.forEach((btn) => {
      setHidden(btn, listing);
      btn.setAttribute("aria-pressed", btn.getAttribute("data-artifact-mode") === S.artifactMode ? "true" : "false");
    });
    if (el.reload) setHidden(el.reload, listing || !ident);
    if (el.menuToggle) setHidden(el.menuToggle, listing || !ident);
    if (listing && S.artifactVersionWrap) setHidden(S.artifactVersionWrap, true);
    else syncVersionPicker(cur);
    syncMenu(cur);
    syncPoll();
  }

  function syncPoll() {
    if (!panel) return;
    const cur = S.currentArtifact;
    const want = S.artifactOpen && !document.hidden && S.artifactMode !== "list" && cur && cur.identifier && !cur.building && !cur.missing;
    if (want && !pollTimer) pollTimer = setInterval(() => { refreshMeta(S.generation, true); }, POLL_MS);
    else if (!want && pollTimer) {
      clearInterval(pollTimer);
      pollTimer = 0;
    }
  }

  function setArtifactOpen(open) {
    const next = Boolean(open);
    if (next === S.artifactOpen) {
      if (next) syncArtifactUi();
      return;
    }
    S.artifactOpen = next;
    if (S.artifactOpen) {
      if (S.memoryOpen) panels.setMemoryOpen(false);
      if (S.skillsOpen) panels.setSkillsOpen(false);
      if (overlays.overlayIsMobile()) sidebar.setHistoryOpen(false);
      else if (window.matchMedia("(max-width: 1100px)").matches) {
        S.root.classList.add("history-collapsed");
        if (typeof sidebar.syncHistory === "function") sidebar.syncHistory();
      }
      picker.closePicker();
      overlays.overlayPush("artifact");
      loadFrame(false);
    } else {
      closeMenu();
      // A hidden page must not keep running; reopening asks for the latest.
      unloadFrame();
      overlays.armOverlayGhost(S.root.querySelector("[data-artifact-close]"));
      overlays.overlayDrop("artifact");
      if (S.artifactMode === "list") S.artifactMode = "preview";
    }
    syncArtifactUi();
    // Only a click moves focus in; a stream opening the pane must not take it.
    if (S.artifactOpen) { if (document.activeElement?.matches("button")) S.artifactPanel?.focus({ preventScroll: true }); }
    else returnFocus(S.artifactPanel, S.artifactToggle && !S.artifactToggle.disabled ? S.artifactToggle : S.input);
    if (ctx.composer && ctx.composer.scheduleFitChatBar) ctx.composer.scheduleFitChatBar();
  }

  // The URL names the version on screen, so the frame can never show one the
  // pane does not know about: a newer version is a different URL and loads,
  // the same one does not. "" until the latest version is known.
  function frameUrl() {
    const cur = S.currentArtifact;
    if (!cur || !cur.identifier || cur.building || cur.missing) return "";
    const version = cur.version || cur.current;
    return version || cur.unresolved ? artifactContentUrl(cur.identifier, version) : "";
  }

  function unloadFrame() {
    if (S.artifactFrame && S.artifactFrame.getAttribute("src") !== "about:blank") S.artifactFrame.src = "about:blank";
  }

  function loadFrame(force) {
    if (!S.artifactFrame || !S.artifactOpen) return;
    const url = frameUrl();
    if (!url) {
      unloadFrame();
      // Nothing to name yet: ask which version is the latest, then load it.
      const cur = S.currentArtifact;
      if (cur && cur.identifier && !cur.building && !cur.missing && resolving !== cur.identifier) refreshMeta(S.generation, false);
      return;
    }
    if (force || S.artifactFrame.getAttribute("src") !== url) {
      hideAlert();
      // Setting src navigates even when it is unchanged: a reload.
      S.artifactFrame.src = url;
    }
  }

  // The latest version changed under a view that follows it.
  function showLatest() {
    S.artifactSourceLoaded = "";
    if (S.artifactMode === "source") loadArtifactSource().catch(() => {});
    loadFrame(false);
  }

  function pulse() {
    if (!S.artifactToggle) return;
    S.artifactToggle.classList.add("is-fresh");
    clearTimeout(freshTimer);
    freshTimer = setTimeout(() => S.artifactToggle.classList.remove("is-fresh"), 4000);
  }

  function noteDrafting(info) {
    if (!info || !WRITES.has(info.tool) || isInline(info)) return;
    const same = activity && activity.phase === "writing" && activity.tool === info.tool;
    activity = {
      phase: "writing",
      tool: info.tool,
      title: info.title || (same ? activity.title : ""),
      identifier: normalizeId(info.identifier),
      chars: Number(info.chars) || 0,
      id: "",
    };
    clearTimeout(activityTimer);
    activityTimer = setTimeout(() => {
      if (activity && activity.phase === "writing") {
        activity = null;
        syncArtifactUi();
      }
    }, 20000);
    const cur = S.currentArtifact;
    if (S.artifactOpen && info.tool === "create_artifact" && !(cur && (cur.identifier || cur.building))) beginPlaceholder(activity.title, cur);
    else if (cur && activity.identifier && cur.identifier === activity.identifier) cur.updating = true;
    syncArtifactUi();
  }

  function beginPlaceholder(title, previous) {
    S.currentArtifact = { identifier: "", title: title || "New artifact", building: true, previous: previous && previous.identifier ? previous : null, visibility: "private" };
    S.artifactMode = "preview";
    S.artifactSourceLoaded = "";
    unloadFrame();
    if (S.artifactSource) S.artifactSource.textContent = "";
  }

  // The call started running (its arguments are complete).
  function startArtifactBuild(event) {
    const info = typeof event === "string" ? { name: "create_artifact", title: event } : event || {};
    if (!WRITES.has(info.name) || isInline(info)) return;
    const id = normalizeId(info.identifier);
    activity = { phase: "saving", tool: info.name, title: info.title || (activity && activity.title) || "", identifier: id, chars: activity ? activity.chars : 0, id: info.id || "" };
    clearTimeout(activityTimer);
    const cur = S.currentArtifact;
    if (cur && cur.building) {
      if (info.title) cur.title = info.title;
    } else if (cur && id && cur.identifier === id) {
      cur.updating = true;
    } else if (S.artifactOpen && info.name === "create_artifact") {
      beginPlaceholder(info.title, cur);
    } else {
      pulse();
    }
    syncArtifactUi();
  }

  // A create/update/edit call settled. Done: show or refresh the page per
  // the open policy; failed: restore what was on screen and say why.
  function noteArtifactResult(rec) {
    if (!rec || !WRITES.has(rec.name)) return;
    const id = normalizeId(rec.identifier);
    if (rec.status !== "done" || !id) {
      finishActivity(rec);
      syncArtifactUi();
      return;
    }
    const curBefore = S.currentArtifact;
    const inlineSkip = isInline(rec) && !(S.artifactOpen && curBefore && curBefore.identifier === id);
    const willShow = !inlineSkip && S.artifactOpen && (!curBefore || !curBefore.identifier || curBefore.building || curBefore.identifier === id);
    finishActivity(rec, { load: !willShow });
    if (rec.name === "create_artifact" && S.syncState === "live") window.fuseSound?.play("artifact", { event: true });
    const cur = S.currentArtifact;
    const current = Number(rec.version) || null;
    if (isInline(rec) && !(S.artifactOpen && cur && cur.identifier === id)) {
      syncArtifactUi();
      return;
    }
    if (S.artifactOpen && (!cur || !cur.identifier || cur.building || cur.identifier === id)) {
      showArtifact(id, rec, { keepMode: true, current }).catch(() => {});
      return;
    }
    const first = distinctArtifacts().filter((trace) => normalizeId(trace.identifier) !== id).length === 0;
    if (!S.artifactOpen && rec.name === "create_artifact" && first && autoOpenOn() && !overlays.overlayIsMobile()) {
      showArtifact(id, rec, { current }).catch(() => {});
      return;
    }
    if (!S.artifactOpen) S.currentArtifact = seedFrom(rec);
    pulse();
    syncArtifactUi();
  }

  async function showArtifact(identifier, seed, opts = {}) {
    identifier = normalizeId(identifier);
    if (!identifier) return;
    const gen = S.generation;
    const prior = S.currentArtifact && S.currentArtifact.identifier === identifier ? S.currentArtifact : {};
    S.currentArtifact = {
      identifier,
      title: (seed && seed.title) || prior.title || "Artifact",
      icon: (seed && seed.icon) || prior.icon || "",
      visibility: (seed && seed.visibility) || prior.visibility || "",
      version: opts.version || null,
      // A closed pane was not polling: what it knew as the latest may be old.
      current: opts.current || (S.artifactOpen && prior.current) || null,
      versions: prior.versions || [],
      history: prior.history || [],
      shared_version: prior.shared_version ?? null,
      share_url: prior.share_url || "",
      url: "/a/" + identifier,
      building: false,
      explicit: Boolean(opts.explicit || (prior.explicit && opts.keepMode)),
    };
    const shown = S.currentArtifact;
    if (prior.identifier !== identifier) metaTag = "";
    if (!opts.keepMode || S.artifactMode === "list") S.artifactMode = "preview";
    S.artifactSourceLoaded = "";
    if (S.artifactSource && (S.artifactMode !== "source" || prior.identifier !== identifier)) S.artifactSource.textContent = "";
    const meta = refreshMeta(gen, false);
    if (!S.artifactOpen) setArtifactOpen(true);
    loadFrame(false);
    syncArtifactUi();
    await meta;
    if (gen === S.generation && S.artifactMode === "source" && S.currentArtifact === shown && S.currentArtifact.identifier && !S.currentArtifact.missing) {
      await loadArtifactSource().catch((error) => showFailure("Could not load source", error));
    }
  }

  async function fetchMeta(id, tag) {
    const res = await fetch("/a/" + encodeURIComponent(id) + "/meta", {
      credentials: "same-origin",
      headers: tag ? { "If-None-Match": tag } : {},
    });
    if (res.status === 304) return null;
    if (!res.ok) {
      // 410: its pages expired; the server says why. The panel treats it as missing.
      const gone = res.status === 410 ? (await res.json().catch(() => null))?.detail : "";
      const error = new Error(gone || (res.status === 404 ? "This artifact was deleted or archived, or is not yours." : `Could not load the artifact (${res.status}).`));
      error.status = res.status === 410 ? 404 : res.status;
      throw error;
    }
    return { tag: res.headers.get("ETag") || "", meta: await res.json() };
  }

  // A poll or an older ask answered after a newer ask would put back what
  // the newer answer (after a share, a pin, a revert) replaced.
  let metaSeq = 0;

  async function refreshMeta(gen, poll) {
    const cur = S.currentArtifact;
    if (!cur || !cur.identifier) return;
    const id = cur.identifier;
    const seq = poll ? metaSeq : ++metaSeq;
    const stale = () => seq !== metaSeq || gen !== S.generation || !S.currentArtifact || S.currentArtifact.identifier !== id;
    if (!poll) resolving = id;
    let got;
    try {
      got = await fetchMeta(id, poll ? metaTag : "");
    } catch (error) {
      if (!poll && seq === metaSeq && resolving === id) resolving = "";
      if (stale()) return;
      if (error.status === 404) {
        S.currentArtifact.missing = true;
        showAlert(error.message);
        unloadFrame();
        syncArtifactUi();
      } else if (!S.currentArtifact.current) {
        // Which version is the latest stays unknown: show whatever it is.
        S.currentArtifact.unresolved = true;
        loadFrame(false);
      }
      return;
    }
    if (!poll && seq === metaSeq && resolving === id) resolving = "";
    if (!got || stale()) return;
    const meta = got.meta;
    const live = S.currentArtifact;
    const before = live.current;
    // Asked before a live event showed a newer version: the next poll's
    // answer is current, this one would put the old page back.
    if (meta.owner && before > meta.version) return;
    metaTag = got.tag;
    // Opened by its share link: the owner works on it by its identifier.
    if (meta.owner && meta.identifier && meta.identifier !== live.identifier) {
      live.identifier = meta.identifier;
      live.url = "/a/" + meta.identifier;
    }
    Object.assign(live, {
      missing: false,
      title: meta.title || live.title,
      icon: meta.icon || "",
      visibility: meta.visibility || live.visibility,
      current: meta.version,
      versions: Array.isArray(meta.versions) ? meta.versions : [],
      history: Array.isArray(meta.history) ? meta.history : [],
      shared_version: meta.shared_version ?? null,
      share_url: meta.share_url || "",
    });
    if (before && meta.version !== before && !live.version) {
      // A newer version landed without this pane being told (another chat,
      // tab or the gallery, a subagent): show it in place, as an open Claude
      // Code artifact does.
      showLatest();
      if (poll) hint(`“${live.title}” updated to v${meta.version}.`);
    } else loadFrame(false);
    syncArtifactUi();
  }

  // Source and diff loads share the one <pre>: only the newest ask fills it.
  let sourceSeq = 0;

  async function loadArtifactSource(diffFrom) {
    const cur = S.currentArtifact;
    if (!cur || !cur.identifier) return;
    const gen = S.generation;
    const seq = ++sourceSeq;
    const ver = cur.version || "";
    const key = cur.identifier + ":" + ver + (diffFrom ? ":diff" + diffFrom : "");
    if (S.artifactSourceLoaded === key) return;
    const base = "/a/" + encodeURIComponent(cur.identifier);
    const url = diffFrom
      ? `${base}/diff?from=${encodeURIComponent(diffFrom)}${ver ? `&to=${encodeURIComponent(ver)}` : ""}`
      : `${base}/source${ver ? `?v=${encodeURIComponent(ver)}` : ""}`;
    const res = await fetch(url, { credentials: "same-origin" });
    const text = await res.text();
    if (seq !== sourceSeq || gen !== S.generation || !S.currentArtifact || key !== S.currentArtifact.identifier + ":" + (S.currentArtifact.version || "") + (diffFrom ? ":diff" + diffFrom : "")) return;
    if (!res.ok) throw new Error("Could not load source");
    S.artifactSourceLoaded = key;
    if (!S.artifactSource) return;
    S.artifactSource.classList.toggle("is-diff", Boolean(diffFrom));
    if (!diffFrom) {
      S.artifactSource.textContent = text;
      return;
    }
    S.artifactSource.innerHTML = (text || "No changes.\n")
      .split("\n")
      .map((line) => {
        const cls = line.startsWith("@@") ? "is-hunk" : line.startsWith("+") && !line.startsWith("+++") ? "is-add" : line.startsWith("-") && !line.startsWith("---") ? "is-del" : "";
        return `<span class="${cls}">${escapeHtml(line)}</span>`;
      })
      .join("\n");
  }

  function setMode(mode) {
    S.artifactMode = mode;
    syncArtifactUi();
    if (mode === "source") loadArtifactSource().catch((error) => showFailure("Could not load source", error));
    if (mode === "preview") loadFrame(false);
  }

  function showAlert(text, fix) {
    if (!el.alert) return;
    fixError = fix || null;
    el.alert.hidden = false;
    el.alert.classList.toggle("is-error", Boolean(fix));
    if (el.alertText) el.alertText.textContent = text;
    if (el.fix) el.fix.hidden = !fix;
  }

  function hideAlert() {
    fixError = null;
    if (el.alert) el.alert.hidden = true;
  }

  function compose(text) {
    if (!text || !S.input) return;
    const now = S.input.value.replace(/\s+$/, "");
    S.input.value = now ? `${now}\n\n${text}` : text;
    S.input.dispatchEvent(new Event("input", { bubbles: true }));
    S.input.focus();
    try { S.input.setSelectionRange(S.input.value.length, S.input.value.length); } catch (_) {}
  }

  // `text` may be a promise (a fetch still out): the write starts now, inside
  // the click as Safari requires, and takes the text when it arrives.
  async function copyText(text, done) {
    try {
      if (typeof text === "string") await navigator.clipboard.writeText(text);
      else if (window.ClipboardItem) await navigator.clipboard.write([new ClipboardItem({ "text/plain": text.then((got) => new Blob([got], { type: "text/plain" })) })]);
      else await navigator.clipboard.writeText(await text);
      hint(done || "Copied.");
    } catch (error) {
      // A text that never arrived failed for its own reason, not the clipboard's.
      const own = typeof text === "string" ? null : await text.then(() => null, (reason) => reason);
      if (own) throw own;
      showFailure("Could not copy", error);
    }
  }

  function openExternal(raw) {
    let url;
    try { url = new URL(raw); } catch (_) { return; }
    if (url.protocol !== "http:" && url.protocol !== "https:") return;
    if (url.origin === location.origin) {
      showAlert("Links to other pages do not resolve inside an artifact; it is one page (use #anchors).");
      return;
    }
    window.fuseConfirm(`Open this link from the artifact in a new tab?\n\n${url.href}`, { confirmLabel: "Open", focusYes: false })
      .then((ok) => ok && window.open(url.href, "_blank", "noopener,noreferrer"));
  }

  // Inline artifacts: frames the themes draw in the reply
  // (iframe[data-artifact-inline-frame], data-id and data-version on each).
  const inline = {
    url: (id, version) => artifactContentUrl(id, version, true),
    height: (id, version) => inlineHeights.get(`${id}:${version}`) || 0,
  };

  function inlineFrame(source) {
    if (!source) return null;
    for (const frame of document.querySelectorAll("iframe[data-artifact-inline-frame]")) {
      if (frame.contentWindow === source) return frame;
    }
    return null;
  }

  // The artifact a frame shows now, named as its messages are.
  function frameShows(source) {
    if (S.artifactFrame && source === S.artifactFrame.contentWindow) {
      const cur = S.currentArtifact;
      return S.artifactOpen && cur && cur.identifier ? { id: cur.identifier, version: viewing(cur) } : null;
    }
    const frame = inlineFrame(source);
    return frame ? { id: frame.dataset.id, version: frame.dataset.version } : null;
  }

  function onInlineMessage(event) {
    const data = event.data;
    if (!data || data.fuseArtifact !== 1 || typeof data.type !== "string") return;
    const frame = inlineFrame(event.source);
    if (!frame) return;
    const clicked = window.fuseFrameGesture?.(frame) === true;
    if (data.type === "choices-hello" || data.type === "choose") {
      choices.onMessage(event.source, frame.dataset.id, frame.dataset.version, data, clicked);
    } else if (data.type === "size") {
      const h = Math.max(INLINE_MIN, Math.min(INLINE_MAX, Math.round(Number(data.h) || 0)));
      inlineHeights.set(`${frame.dataset.id}:${frame.dataset.version}`, h);
      if (frame.style.height === h + "px") return;
      frame.style.height = h + "px";
    } else if (data.type === "error") {
      const note = frame.closest("[data-artifact-inline]")?.querySelector("[data-artifact-inline-note]");
      if (note) {
        note.textContent = "Page error";
        note.title = String(data.message || "Error").slice(0, 600);
        note.hidden = false;
      }
    } else if (data.type === "open" && clicked) {
      openExternal(String(data.url || ""));
    } else if (data.type === "copy" && clicked) {
      copyText(String(data.text || "").slice(0, 200000), "Copied from the artifact.");
    } else if (data.type === "compose" && clicked) {
      compose(String(data.text || "").slice(0, 20000));
      hint("Added from the artifact to your message.");
    }
  }

  // The theme changed: inline pages load again in it.
  function restyleInline() {
    document.querySelectorAll("iframe[data-artifact-inline-frame]").forEach((frame) => {
      const url = inline.url(frame.dataset.id, frame.dataset.version);
      if (frame.getAttribute("src") !== url) frame.src = url;
    });
  }

  function onFrameMessage(event) {
    if (!S.artifactFrame || event.source !== S.artifactFrame.contentWindow) {
      onInlineMessage(event);
      return;
    }
    const data = event.data;
    if (!data || data.fuseArtifact !== 1 || typeof data.type !== "string") return;
    const cur = S.currentArtifact;
    const src = S.artifactFrame.getAttribute("src") || "";
    const want = frameUrl();
    if (!S.artifactOpen || S.artifactMode !== "preview" || !cur || !cur.identifier || cur.building || cur.missing || !want || src === "about:blank" || src !== want) return;
    const key = `${cur.identifier}:${cur.version || ""}`;
    // Only a click in the page may reach the clipboard, the message box or a
    // confirm (app.js fuseFrameGesture); a page acting by itself may not.
    const clicked = window.fuseFrameGesture?.(S.artifactFrame) === true;
    if (data.type === "error") {
      const message = String(data.message || "Error").slice(0, 600);
      const where = String(data.where || "").slice(0, 200);
      showAlert(`Page error: ${message.slice(0, 240)}${where ? ` (${where.slice(0, 60)})` : ""}`, { message, where });
    } else if (data.type === "open" && clicked) {
      openExternal(String(data.url || ""));
    } else if (data.type === "copy" && clicked) {
      copyText(String(data.text || "").slice(0, 200000), "Copied from the artifact.");
    } else if (data.type === "compose" && clicked) {
      compose(String(data.text || "").slice(0, 20000));
      hint("Added from the artifact to your message.");
    } else if (data.type === "backdrop" && clicked) {
      saveBackdrop(data);
    } else if ((data.type === "choices-hello" || data.type === "choose") && cur) {
      choices.onMessage(event.source, cur.identifier, viewing(cur), data, clicked);
    } else if (data.type === "scroll" && key) {
      scrolls.set(key, Math.max(0, Number(data.y) || 0));
    } else if (data.type === "ready" && key && scrolls.get(key)) {
      S.artifactFrame.contentWindow.postMessage({ fuseArtifact: 1, type: "scroll", y: scrolls.get(key) }, "*");
    }
  }

  // window.fuse.setBackdrop in the page, or a choices card's backdrop: store
  // it as one of the user's backdrops (POST /api/backdrops) and draw it behind
  // this theme at once. A full shelf first asks which of them it replaces.
  // True once it is the backdrop.
  async function saveBackdrop(data) {
    const name = String(data.name || "").replace(/[\p{Cc}\p{Cf}]/gu, "").trim().slice(0, 40) || "Custom backdrop";
    const scheme = data.scheme === "light" ? "light" : "dark";
    const html = typeof data.html === "string" ? data.html : "";
    if (!html) return;
    if (new TextEncoder().encode(html).length > 131072) {
      showFailure("Could not save the backdrop", new Error("The backdrop is larger than 128 KB."));
      return;
    }
    const appearance = window.FuseChatAppearance;
    const post = (replace) => net.api("/api/backdrops", { method: "POST", body: JSON.stringify({ name, scheme, html, replace }) });
    let replace = null;
    // The user's list loads when first wanted (chat-appearance.js): a full
    // shelf goes straight to the replacement picker.
    await appearance?.loadCustomBackdrops?.();
    if (appearance?.customCount >= appearance?.customMax) {
      replace = await appearance.chooseReplacement(name);
      if (!replace) return;
    } else if (!(await window.fuseConfirm(`Use “${name}” as your backdrop?`, { confirmLabel: "Use backdrop", focusYes: false }))) {
      return;
    }
    try {
      let saved;
      try {
        saved = (await post(replace)).backdrop;
      } catch (error) {
        // Filled up elsewhere since this page loaded its list.
        if (error.status !== 409 || replace) throw error;
        await appearance?.loadCustomBackdrops?.(true);
        replace = await appearance?.chooseReplacement?.(name);
        if (!replace) return;
        saved = (await post(replace)).backdrop;
      }
      const key = appearance?.addCustomBackdrop?.(saved, replace);
      if (!key) throw new Error("The server sent no backdrop.");
      appearance.setBackdrop(key);
      hint(`“${saved.name}” is now your backdrop.`);
      return true;
    } catch (error) {
      showFailure("Could not save the backdrop", error);
    }
    return false;
  }

  function fixWithModel() {
    const cur = S.currentArtifact;
    if (!fixError || !cur) return;
    const ver = viewing(cur);
    compose(`The artifact “${cur.title}” (${cur.identifier}${ver ? `, v${ver}` : ""}) shows this error in the browser: ${fixError.message}${fixError.where ? ` (at ${fixError.where})` : ""}. Please fix it.`);
    hideAlert();
  }

  async function act(name) {
    const cur = S.currentArtifact;
    closeMenu();
    if (!cur || !cur.identifier) return;
    if (name === "reload") {
      S.artifactSourceLoaded = "";
      if (S.artifactMode === "source") loadArtifactSource().catch((error) => showFailure("Could not load source", error));
      else loadFrame(true);
      return;
    }
    const gen = S.generation;
    const same = () => gen === S.generation && S.currentArtifact?.identifier === cur.identifier;
    const lock = MUTATING_ACTS.has(name) ? `${cur.identifier}:${name}` : "";
    if (lock) {
      if (busyActs.has(lock)) return;
      busyActs.add(lock);
    }
    const base = "/a/" + encodeURIComponent(cur.identifier);
    const post = (path, body) => net.api(base + path, { method: "POST", body: JSON.stringify(body || {}) });
    try {
      if (name === "share") {
        const going = cur.visibility === "public" ? "private" : "public";
        const made = post("/visibility", { visibility: going }).then((data) => {
          cur.visibility = data.visibility;
          cur.share_url = data.share_url;
          return absolute(data.share_url || "");
        });
        if (going === "public") await copyText(made, "Shared. Link copied: anyone with it can view the page.");
        else {
          await made;
          hint("Stopped sharing. The link no longer works for anyone else.");
        }
      } else if (name === "copy-link") {
        await copyText(absolute(cur.visibility === "public" ? cur.share_url || cur.url : cur.url), cur.visibility === "public" ? "Share link copied." : "Link copied. Only you can open it.");
      } else if (name === "pin") {
        const data = await post("/pin", { version: cur.shared_version ? null : viewing(cur) });
        cur.shared_version = data.shared_version;
        hint(data.shared_version ? `Viewers now see v${data.shared_version} only.` : "Viewers now see the latest version.");
      } else if (name === "rotate") {
        if (!(await window.fuseConfirm("Reset the share link? The current link stops working for everyone.", { confirmLabel: "Reset link", danger: true }))) return;
        const made = post("/rotate-link").then((data) => {
          cur.share_url = data.share_url;
          return absolute(data.share_url);
        });
        await copyText(made, "New share link copied. The old one no longer works.");
      } else if (name === "copy-source") {
        const source = fetch(`${base}/source${cur.version ? `?v=${cur.version}` : ""}`, { credentials: "same-origin" }).then((res) => {
          if (!res.ok) throw new Error("Could not load source");
          return res.text();
        });
        await copyText(source, "Source copied.");
      } else if (name === "diff") {
        const items = versionsOf(cur);
        const at = viewing(cur);
        const prev = items[items.findIndex((item) => item.version === at) - 1];
        if (!prev) return;
        S.artifactMode = "source";
        syncArtifactUi();
        await loadArtifactSource(prev.version);
        return;
      } else if (name === "revert") {
        const at = viewing(cur);
        const data = await post("/revert", { version: at });
        cur.version = null;
        cur.current = data.version;
        hint(`Restored v${at} as v${data.version}.`);
        if (same()) showLatest();
      }
      if (!same()) return;
      metaTag = "";
      await refreshMeta(gen, false);
    } catch (error) {
      if (same()) showFailure("Could not finish the artifact action", error);
    } finally {
      if (lock) busyActs.delete(lock);
    }
  }

  function closeMenu() {
    if (!el.menu || el.menu.hidden) return;
    el.menu.hidden = true;
    if (el.menuToggle) el.menuToggle.setAttribute("aria-expanded", "false");
  }

  function toggleMenu() {
    if (!el.menu) return;
    const open = el.menu.hidden;
    el.menu.hidden = !open;
    if (el.menuToggle) el.menuToggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) el.menu.querySelector("button:not([hidden]), a:not([hidden])")?.focus();
  }

  // /artifacts: this chat's artifacts only, oldest first; a new chat has none,
  // even in a project. Other chats' artifacts live on the /artifacts page.
  // Only the newest list asked for fills the list, and only while it shows.
  let listSeq = 0;

  async function openList() {
    S.artifactMode = "list";
    listItems = null;
    const seq = ++listSeq;
    const gen = S.generation;
    if (!S.artifactOpen) setArtifactOpen(true);
    else syncArtifactUi();
    renderList();
    let items = [];
    try {
      const data = S.currentId ? await net.api(`/artifacts/list?thread=${encodeURIComponent(S.currentId)}`) : { items: [] };
      if (Array.isArray(data.items)) items = data.items;
    } catch (error) {
      if (seq !== listSeq || gen !== S.generation || S.artifactMode !== "list") return;
      showFailure("Could not list artifacts", error);
    }
    if (seq !== listSeq || gen !== S.generation || S.artifactMode !== "list") return;
    listItems = items;
    renderList();
    el.list?.querySelector("[data-artifact-pick]")?.focus({ preventScroll: true });
  }

  function renderList() {
    if (!el.list) return;
    if (listItems === null) {
      el.list.innerHTML = '<p class="chat-artifact-list-empty">Loading…</p>';
      return;
    }
    const here = new Set([...artifactsInThread(), ...screenArtifacts()].map((trace) => normalizeId(trace.identifier)));
    const items = listItems.map((item) => ({ ...item, in_thread: item.in_thread || here.has(item.identifier) }));
    const project = S.root.classList.contains("is-project");
    const row = (item) => `<li class="chat-artifact-row">
        <button type="button" class="chat-artifact-row-open" data-artifact-pick="${escapeHtml(item.identifier)}" data-in-thread="${item.in_thread ? "1" : ""}">
          <span class="chat-artifact-row-icon" aria-hidden="true">${GLYPH}</span>
          <span class="chat-artifact-row-copy"><span class="chat-artifact-row-title">${escapeHtml(item.title)}</span>
          <small>v${escapeHtml(String(item.version))}${item.visibility === "public" ? sep() + "shared" : ""}</small></span>
        </button>
        <button type="button" class="chat-artifact-tool" data-artifact-copy="${escapeHtml(item.visibility === "public" ? item.share_url : item.url)}" aria-label="Copy link to ${escapeHtml(item.title)}">Copy link</button>
      </li>`;
    const head = `<h3 class="chat-artifact-list-head">${project ? "This project" : "This chat"}</h3>`;
    el.list.innerHTML = (items.length ? `${head}<ul class="chat-artifact-rows">${items.map(row).join("")}</ul>`
      : `<p class="chat-artifact-list-empty">No artifacts in this ${project ? "project" : "chat"} yet. Ask for a chart, a dashboard or a document and it shows up here.</p>`)
      + '<p class="chat-artifact-list-foot"><a href="/artifacts">All artifacts</a></p>';
  }

  async function pickFromList(id, inThread) {
    const gen = S.generation;
    if (!inThread && S.currentId) {
      try {
        await net.api("/a/" + encodeURIComponent(id) + "/attach", { method: "POST", body: JSON.stringify({ thread_id: S.currentId }) });
      } catch (error) {
        showFailure("Could not attach the artifact", error);
      }
      if (gen !== S.generation) return;
    }
    const item = (listItems || []).find((entry) => entry.identifier === id) || {};
    await showArtifact(id, item, { explicit: true });
  }

  // The latest published version of each artifact this transcript shows.
  function versionMarks() {
    const marks = new Map();
    artifactsInThread().forEach((trace) => {
      if (!WRITES.has(trace.name) || trace.status !== "done" || trace.version == null) return;
      const id = normalizeId(trace.identifier);
      const version = Number(trace.version) || 0;
      if (!marks.has(id) || marks.get(id).version < version) marks.set(id, { version, title: trace.title || "Artifact" });
    });
    return marks;
  }

  // Undo, rewind or delete cut later versions out of the chat, but the
  // artifact keeps them: offer to put it back where the chat now ends.
  function offerRestore(before) {
    if (!before || !window.fuseUI) return;
    const after = versionMarks();
    for (const [id, was] of before) {
      const now = after.get(id);
      if (!now || now.version >= was.version) continue;
      const toast = window.fuseUI.toast({
        key: `artifact-rewind:${id}`,
        kind: "idle",
        title: now.title,
        msg: `The chat now ends at v${now.version}; the artifact still has v${was.version}.`,
        actionLabel: `Restore v${now.version}`,
        ttl: 20000,
        onAction: async () => {
          const lock = `${id}:revert`;
          if (busyActs.has(lock)) return;
          busyActs.add(lock);
          try {
            const data = await net.api(`/a/${encodeURIComponent(id)}/revert`, { method: "POST", body: JSON.stringify({ version: now.version }) });
            toast.close();
            hint(`Restored v${now.version} of “${now.title}” as v${data.version}.`);
            if (S.artifactOpen && S.currentArtifact && S.currentArtifact.identifier === id) {
              S.currentArtifact.version = null;
              S.currentArtifact.current = data.version;
              metaTag = "";
              showLatest();
              refreshMeta(S.generation, false);
            }
          } catch (error) {
            showFailure("Could not restore the artifact", error);
          } finally {
            busyActs.delete(lock);
          }
        },
      });
    }
  }

  function toggleLatest() {
    if (S.artifactOpen) {
      setArtifactOpen(false);
      return;
    }
    const cur = S.currentArtifact;
    if (cur && (cur.identifier || cur.building)) {
      if (cur.identifier) showArtifact(cur.identifier, cur, { keepMode: true }).catch((error) => showFailure("Could not open artifact", error));
      else setArtifactOpen(true);
      return;
    }
    // Main's newest first; a subagent's view, or a main with none, the newest on screen.
    const last = (S.root.classList.contains("is-agent-view") ? null : latestArtifact()) || screenArtifacts().at(-1);
    if (last) showArtifact(last.identifier, last).catch((error) => showFailure("Could not open artifact", error));
    else openList();
  }

  function applyWidth(px) {
    if (!px || !S.root.style) return;
    S.root.style.setProperty("--chat-artifact", `${Math.round(px)}px`);
  }

  function bindResize() {
    if (!el.resize) return;
    try { applyWidth(Number(localStorage.getItem(WIDTH_KEY)) || 0); } catch (_) {}
    const clamp = (px) => Math.max(320, Math.min(px, S.root.getBoundingClientRect().width - 360));
    const save = (px) => { try { localStorage.setItem(WIDTH_KEY, String(Math.round(px))); } catch (_) {} };
    el.resize.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      el.resize.setPointerCapture(event.pointerId);
      S.root.classList.add("is-artifact-resizing");
      const right = S.root.getBoundingClientRect().right;
      let width = 0;
      const move = (ev) => { width = clamp(right - ev.clientX); applyWidth(width); };
      const up = () => {
        el.resize.removeEventListener("pointermove", move);
        el.resize.removeEventListener("pointerup", up);
        el.resize.removeEventListener("pointercancel", up);
        S.root.classList.remove("is-artifact-resizing");
        if (width) save(width);
      };
      el.resize.addEventListener("pointermove", move);
      el.resize.addEventListener("pointerup", up);
      el.resize.addEventListener("pointercancel", up);
    });
    el.resize.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      const width = clamp(S.artifactPanel.getBoundingClientRect().width + (event.key === "ArrowLeft" ? 32 : -32));
      applyWidth(width);
      save(width);
    });
  }

  // Wires the pane's own controls; chat.js calls this once.
  function bind() {
    if (!panel) return;
    S.artifactToggle?.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      toggleLatest();
    });
    S.artifactClose?.addEventListener("click", (event) => {
      event.preventDefault();
      setArtifactOpen(false);
    });
    S.artifactBackdrop?.addEventListener("click", () => setArtifactOpen(false));
    S.artifactModeBtns.forEach((btn) => btn.addEventListener("click", (event) => {
      event.preventDefault();
      setMode(btn.getAttribute("data-artifact-mode") || "preview");
    }));
    S.artifactVersionEl?.addEventListener("change", () => {
      const cur = S.currentArtifact;
      if (!cur || !cur.identifier) return;
      const picked = Number(S.artifactVersionEl.value) || null;
      cur.version = picked && picked !== cur.current ? picked : null;
      S.artifactSourceLoaded = "";
      loadFrame(false);
      if (S.artifactMode === "source") loadArtifactSource().catch((error) => showFailure("Could not load source", error));
      syncArtifactUi();
    });
    el.listToggle?.addEventListener("click", () => {
      if (S.artifactMode === "list") {
        const cur = S.currentArtifact;
        setMode("preview");
        if (!(cur && cur.identifier)) setArtifactOpen(false);
      } else openList();
    });
    el.menuToggle?.addEventListener("click", (event) => {
      event.stopPropagation();
      toggleMenu();
    });
    el.menu?.addEventListener("click", (event) => {
      const item = event.target.closest("[data-artifact-act]");
      if (!item || item.tagName === "A") {
        if (item) closeMenu();
        return;
      }
      event.preventDefault();
      act(item.getAttribute("data-artifact-act"));
    });
    el.auto?.addEventListener("change", () => {
      try { localStorage.setItem(AUTO_KEY, el.auto.checked ? "1" : "0"); } catch (_) {}
    });
    el.expand?.addEventListener("click", () => {
      const wide = !S.root.classList.contains("is-artifact-wide");
      S.root.classList.toggle("is-artifact-wide", wide);
      el.expand.setAttribute("aria-pressed", wide ? "true" : "false");
    });
    el.fix?.addEventListener("click", fixWithModel);
    el.alertClose?.addEventListener("click", hideAlert);
    el.list?.addEventListener("click", (event) => {
      const copy = event.target.closest("[data-artifact-copy]");
      if (copy) {
        copyText(absolute(copy.getAttribute("data-artifact-copy")), "Link copied.");
        return;
      }
      const pick = event.target.closest("[data-artifact-pick]");
      if (pick) pickFromList(pick.getAttribute("data-artifact-pick"), pick.getAttribute("data-in-thread") === "1").catch((error) => showFailure("Could not open artifact", error));
    });
    document.addEventListener("click", (event) => {
      if (el.menu && !el.menu.hidden && !el.menu.contains(event.target) && event.target !== el.menuToggle) closeMenu();
    });
    document.addEventListener("keydown", (event) => {
      // A terminal's keys are the shell's (Ctrl+] is telnet's escape).
      if (event.target instanceof Element && event.target.closest("[data-terminal]")) return;
      if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key === "]") {
        event.preventDefault();
        toggleLatest();
      } else if (event.key === "Escape" && el.menu && !el.menu.hidden) {
        event.preventDefault();
        event.stopPropagation();
        closeMenu();
        el.menuToggle?.focus();
      }
    }, true);
    document.addEventListener("visibilitychange", syncPoll);
    document.addEventListener("fuse-appearance", () => { loadFrame(false); restyleInline(); });
    window.addEventListener("message", onFrameMessage);
    bindResize();
  }

  return {
    artifactsInThread,
    bind,
    distinctArtifacts,
    followThread,
    inline,
    latestArtifact,
    loadArtifactSource,
    noteArtifactResult,
    noteDrafting,
    offerRestore,
    openList,
    refreshChoices: () => choices.refresh(),
    versionMarks,
    rememberLatestArtifact,
    setArtifactOpen,
    showArtifact,
    startArtifactBuild,
    syncArtifactUi,
    syncToggle,
    artifactContentUrl,
  };
}

export { artifactContentUrl, normalizeId };
