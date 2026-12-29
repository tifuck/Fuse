// Permission request queue: cards, countdowns, decisions.
import { S } from '../state.js';

function autoChipTitle(judge) {
  if (judge && judge.kind === "local") return `Auto: local judge (${judge.model || "local model"}) allows routine calls`;
  if (judge && judge.kind === "jev") return "Auto: Jev via OpenRouter allows routine calls";
  return "Auto: a reviewer model allows routine calls";
}

let permTick = 0;
// The ask shown when several wait: the others are reached with its arrows.
let permFront = "";

// Cards already announced, and those already warned at 15 seconds left.
const permSpoken = new Set();
const permWarned = new Set();
// Asks answered or otherwise settled. One never waits again, so a read that
// started before its answer must not bring its card back.
const permSettled = new Set();

function speakPerm(rec) {
  if (permSpoken.has(rec.id)) return;
  permSpoken.add(rec.id);
  globalThis.fuseSound?.play("permission", { event: true });
  const copy = permCardCopy(rec);
  const who = rec.requester && rec.requester !== "Main agent" ? ` from ${rec.requester}` : "";
  globalThis.fuseAnnounce?.(`Permission needed${who}: ${copy.action}${copy.path ? " " + copy.path : ""}. Allow or Deny.`, true);
  // Without Web Push (desktop app) a card nobody is looking at times out unseen.
  if (!(document.visibilityState === "visible" && document.hasFocus())) {
    globalThis.fusePush?.show(S.currentId, "Fuse: Permission needed", `${copy.action}${copy.path ? " " + copy.path : ""}`, () => {});
  }
}

const PERM_TOTAL_S = 60;

function permToolLabel(tool) {
  return ({
    read_file: "Read file",
    write_file: "Write file",
    copy_file: "Copy",
    search_replace: "Edit file",
    list_dir: "List folder",
    grep: "Search folder",
    glob: "Find files",
    run_terminal_command: "Run command",
    spawn_subagent: "Start subagent in",
  })[tool] || (tool || "Action").replace(/_/g, " ");
}

function permGrantKind(rec) {
  if (rec.grant_kind === "file" || rec.grant_kind === "dir") return rec.grant_kind;
  if (rec.secret || rec.tool === "read_file" || rec.tool === "write_file" || rec.tool === "search_replace" || rec.tool === "copy_file") return "file";
  if (rec.tool === "list_dir" || rec.tool === "grep" || rec.tool === "glob") return "dir";
  return rec.tool === "run_terminal_command" || rec.tool === "spawn_subagent" ? "dir" : "";
}

function permGrantPath(rec) {
  return String(rec.grant_value || rec.path || rec.cwd || "").trim();
}

function permCardCopy(rec) {
  if (rec.perm_kind === "memory") {
    const desc = String(rec.description || "").trim();
    const verb = rec.tool === "forget" ? "Forget memory"
      : desc.startsWith("Update") ? "Update memory" : "Save memory";
    return {
      action: verb,
      noun: "memory",
      path: String(rec.path || "").trim(),
      why: desc || verb,
      command: "",
      description: String(rec.command || "").trim(),
      host: "",
      once: true,
    };
  }
  if (rec.perm_kind === "history") {
    // Replayed asks may have lost their description. The scope is the same for all three tools.
    return {
      action: "Search and read chat history",
      noun: "history",
      path: String(rec.path || "").trim(),
      why: "",
      command: "",
      description: "Includes archived chats. Read-only, for this turn only.",
      host: "",
      once: true,
    };
  }
  if (rec.perm_kind === "artifact" || /_artifact$/.test(rec.tool || "")) {
    // A model changing a page anyone with its link can see (permissions.review_artifact).
    return {
      action: rec.tool === "create_artifact" ? "Republish shared artifact" : "Change shared artifact",
      noun: "artifact",
      path: String(rec.path || "").trim(),
      why: "Shared publicly",
      command: "",
      description: String(rec.description || "").replace(/\s+/g, " ").trim(),
      host: "",
      once: true,
    };
  }
  if (rec.perm_kind === "skill") {
    // A skill's script files copied to a machine (permissions.review_skill):
    // the description's first line is the file count, the second who made it.
    const [count, ...source] = String(rec.description || "").split("\n");
    return {
      action: `Load skill ${String(rec.command || "").trim()}`,
      noun: "skill",
      path: String(rec.path || "").trim(),
      why: count.trim(),
      command: "",
      description: source.join(" ").trim(),
      host: rec.host || "",
      once: true,
    };
  }
  if (rec.perm_kind === "env") {
    // A command that gets an environment secret (permissions.review_env):
    // rec.path is the secret's name, the value is never sent here.
    return {
      action: `Use secret ${String(rec.path || "").trim()}`,
      noun: "secret",
      path: String(rec.cwd || "").trim(),
      why: "Environment secret",
      command: String(rec.command || "").trim(),
      description: String(rec.description || "").replace(/\s+/g, " ").trim(),
      host: rec.host || "",
    };
  }
  const kind = permGrantKind(rec);
  const path = permGrantPath(rec);
  const noun = kind === "file" ? "file" : "folder";
  // A copy keeps its own verb: it reads a secret-named file to send it on.
  const copy = rec.tool === "copy_file";
  const verb = rec.secret && !copy ? "Read secret" : permToolLabel(rec.tool);
  // Any non-trivial command asks even inside the project; only say
  // "outside" when the gate said so (reconnect-seeded cards carry no reasons).
  const shell = rec.tool === "run_terminal_command" || rec.tool === "monitor";
  const outside = (rec.reasons || []).some((r) => String(r).includes("outside"));
  const secret = rec.secret || (copy && (rec.reasons || []).some((r) => String(r).includes("secret")));
  const why = secret ? "Secret-named file" : (shell && !outside ? "Command needs approval" : "Outside allowed folders");
  return {
    action: verb,
    noun,
    path,
    why,
    command: shell ? String(rec.command || "").trim() : "",
    // The model's label for the command, above it as in Claude Code's dialog.
    // A file ask carries one only when Auto's judge rated it risky (permissions._flag_payload).
    description: String(rec.description || "").replace(/\s+/g, " ").trim(),
    host: rec.host || "",
  };
}

function pendingForUser(rec) {
  return rec.status === "pending" && (!S.threadBypass || rec.perm_kind === "history" || rec.perm_kind === "memory");
}

function permLeftS(expiresAt) {
  const t = Date.parse(expiresAt || "");
  if (!Number.isFinite(t)) return null;
  return Math.max(0, (t - Date.now()) / 1000);
}

function fmtPermCountdown(expiresAt) {
  const left = permLeftS(expiresAt);
  if (left == null) return "";
  const s = Math.floor(left);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function permCardSignature(rec) {
  return [rec.tool, rec.host, rec.path, rec.cwd, rec.command, rec.description || "", rec.requester, rec.secret ? "1" : "0", rec.grant_kind || "", rec.grant_value || "", (rec.reasons || []).join("|"), rec.batch || 0, rec.batch_allow || 0].join("\0");
}

function mixRgb(a, b, t) {
  const u = Math.max(0, Math.min(1, t));
  return `rgb(${Math.round(a[0] + (b[0] - a[0]) * u)} ${Math.round(a[1] + (b[1] - a[1]) * u)} ${Math.round(a[2] + (b[2] - a[2]) * u)})`;
}

let _permThemeCache = { key: "", brass: null, yellow: null, red: null };

function stopPermTick() {
  if (!permTick) return;
  window.clearTimeout(permTick);
  permTick = 0;
}

// Subagent asks live in child runs, which can outlive the parent turn and
// never appear in the parent snapshot; only the main agent's asks are
// settled by a parent snapshot or terminal event. Child cards still expire
// via expires_at or are resolved by their own agent.* permission updates.
function permFromSubagent(rec) {
  const who = rec && (rec.requester_label || rec.requester);
  if (who && typeof who === "object") return who.role === "subagent";
  const text = String(who || "").trim();
  if (!text || text.toLowerCase() === "main agent") return false;
  try {
    const parsed = JSON.parse(text);
    if (parsed && typeof parsed === "object") return parsed.role === "subagent";
  } catch (_) {}
  return true;
}

export function createQueue(ctx) {
  const { menu, net, sync, ui } = ctx;
    async function hydratePermissionCards(flow) {
    flow.querySelectorAll("[data-perm-id]").forEach((card) => {
      // A node property, not an attribute: the flow reconcile strips
      // attributes its template lacks, and a refill would erase the user's edit.
      if (card._hydrated) return;
      card._hydrated = true;
      const id = card.getAttribute("data-perm-id");
      const body = card.querySelector("[data-perm-body]");
      if (!id || !body) return;
      net.api("/skills/proposals/" + encodeURIComponent(id)).then((data) => {
        if (typeof data.body === "string" && !body.value) body.value = data.body;
      }).catch(() => { card._hydrated = false; });
    });
  }

    const permPending = new Set();

    function setCardBusy(id, busy) {
    const card = permQueueList && permQueueList.querySelector(`[data-perm-card="${CSS.escape(id)}"]`);
    if (!card) return;
    card.querySelectorAll("[data-perm-decide], [data-perm-extend], [data-perm-always]").forEach((btn) => {
      if (btn.matches("[data-perm-always]") && !btn.parentElement?.querySelector("[data-perm-always-menu]")) return;
      btn.disabled = busy;
    });
  }

    const permQueueEl = S.root.querySelector("[data-perm-queue]");

    const permQueueList = S.root.querySelector("[data-perm-queue-list]");

    const permChipLabel = S.root.querySelector("[data-perm-chip-label]");

    function acceptPermThread(data) {
    if (data && Object.prototype.hasOwnProperty.call(data, "bypass_permissions")) {
      S.threadBypass = Boolean(data.bypass_permissions);
    }
    if (data && Object.prototype.hasOwnProperty.call(data, "auto_permissions")) {
      S.threadAuto = Boolean(data.auto_permissions);
    }
    syncPermChip();
    clearMainAgentPermCards();
    // The public run carries no message; the live reply is in the snapshot.
    const live = data?.run && (data.messages || []).find((msg) => msg.id === data.run.message_id);
    if (live) syncPermQueueFromMessage(live);
    renderPermQueue();
  }

    function syncPermChip() {
    if (!S.permChip) return;
    const mode = S.threadBypass ? "bypass" : (S.threadAuto ? "auto" : "ask");
    S.permChip.classList.toggle("is-on", mode !== "ask");
    S.permChip.classList.toggle("is-auto", mode === "auto");
    S.permChip.classList.toggle("is-bypass", mode === "bypass");
    S.permChip.setAttribute("aria-expanded", S.permsOpen ? "true" : "false");
    const title = mode === "bypass"
      ? "Bypass: asks only for chat history"
      : (mode === "auto" ? autoChipTitle(S.autoJudge) : "Ask: permission prompts on");
    S.permChip.setAttribute("title", title);
    const label = mode === "bypass" ? "Bypass" : (mode === "auto" ? "Auto" : "Ask");
    if (permChipLabel) permChipLabel.textContent = label;
    // The spoken name starts with the visible word so voice control can say it;
    // the button opens the menu, so it carries no pressed state.
    S.permChip.setAttribute("aria-label", `${label}, permissions: ${mode === "bypass" ? "asks only for chat history" : mode === "auto" ? "auto-approve" : "prompts on"}`);
    menu.paintPermsMode();
  }

    function upsertPermCard(rec, paint = true) {
    if (!rec || !rec.id) return;
    if (rec.status && rec.status !== "pending") {
      permSettled.add(rec.id);
      if (S.permCards.delete(rec.id) && paint) renderPermQueue();
      return;
    }
    if (permSettled.has(rec.id)) return;
    const prev = S.permCards.get(rec.id) || {};
    const next = { ...prev, ...rec, status: "pending" };
    if (!(next.expires_at || next.expiresAt) && (prev.expires_at || prev.expiresAt)) {
      next.expires_at = prev.expires_at || prev.expiresAt;
    }
    const left = permLeftS(next.expires_at || next.expiresAt);
    if (left == null || left <= 0) {
      if (S.permCards.delete(rec.id) && paint) renderPermQueue();
      return;
    }
    S.permCards.set(rec.id, next);
    if (paint) renderPermQueue();
  }

    function syncPermQueueFromMessage(msg) {
    const rows = Array.isArray(msg && msg.permissions) ? msg.permissions : [];
    let changed = false;
    rows.forEach((perm) => {
      if (!perm || perm.kind !== "tool_permission" || !perm.id) return;
      if (perm.status === "pending") {
        const left = permLeftS(perm.expires_at || perm.expiresAt);
        if (left == null || left <= 0) {
          if (S.permCards.has(perm.id)) {
            S.permCards.delete(perm.id);
            changed = true;
          }
          return;
        }
        upsertPermCard(perm, false);
        changed = true;
      } else {
        permSettled.add(perm.id);
        if (S.permCards.delete(perm.id)) changed = true;
      }
    });
    if (changed) renderPermQueue();
  }

    function seedPendingPermCards(panel) {
    // Subagent asks live in child runs, not the thread transcript: after a
    // reload or socket resync the durable pending list is the only way to
    // restore their cards. Stale entries self-drop via expires_at.
    if (!panel || !Array.isArray(panel.pending)) return;
    let changed = false;
    panel.pending.forEach((perm) => {
      if (!perm || perm.kind !== "tool_permission" || !pendingForUser(perm) || !perm.id) return;
      upsertPermCard(perm, false);
      changed = true;
    });
    if (changed) renderPermQueue();
  }

    async function seedPendingFromServer(id) {
    try {
      const panel = await net.api(`/chat/threads/${encodeURIComponent(id)}/permissions`);
      if (id !== S.currentId) return;
      seedPendingPermCards(panel);
    } catch (error) { /* card replay is best effort */ }
  }

    function parseCssRgb(raw, fallback) {
    const text = String(raw || "").trim() || fallback;
    if (text.charAt(0) === "#") {
      const hex = text.length === 4
        ? text.slice(1).split("").map((ch) => ch + ch).join("")
        : text.slice(1, 7);
      return [parseInt(hex.slice(0, 2), 16), parseInt(hex.slice(2, 4), 16), parseInt(hex.slice(4, 6), 16)];
    }
    const m = text.match(/rgba?\(\s*([0-9.]+)\s*[, ]\s*([0-9.]+)\s*[, ]\s*([0-9.]+)/);
    if (m) return [Number(m[1]), Number(m[2]), Number(m[3])];
    return parseCssRgb(fallback, "#A5D8FF");
  }

    function permThemeColors(el) {
    // Theme variables are identical for every card; resolve them once per
    // theme instead of forcing computed style on each card per frame.
    const root = document.documentElement;
    const key = `${root.getAttribute("data-chat-view") || ""}/${root.getAttribute("data-chat-theme") || ""}/${root.getAttribute("data-chat-scheme") || ""}/${root.style.cssText || ""}`;
    if (_permThemeCache.key === key && _permThemeCache.brass) return _permThemeCache;
    const theme = getComputedStyle(el);
    _permThemeCache = {
      key,
      brass: parseCssRgb(theme.getPropertyValue("--ask-accent") || theme.getPropertyValue("--brass"), "#A5D8FF"),
      yellow: parseCssRgb(theme.getPropertyValue("--status-live"), "#FBBF24"),
      red: parseCssRgb(theme.getPropertyValue("--fault"), "#F87171"),
    };
    return _permThemeCache;
  }

    function permUrgencyColor(el, frac) {
    const { brass, yellow, red } = permThemeColors(el);
    const spent = 1 - Math.max(0, Math.min(1, frac));
    if (spent < 0.45) return mixRgb(brass, yellow, spent / 0.45);
    return mixRgb(yellow, red, (spent - 0.45) / 0.55);
  }

    function renderPermQueue() {
    if (!permQueueEl || !permQueueList) return;
    for (const [id, rec] of S.permCards) {
      const left = permLeftS(rec.expires_at || rec.expiresAt);
      if (rec.status !== "pending" || left == null || left <= 0) S.permCards.delete(id);
    }
    const pending = [...S.permCards.values()].filter(pendingForUser);
    const want = new Set(pending.map((rec) => rec.id));
    [...permQueueList.children].forEach((el) => {
      const id = el.getAttribute("data-perm-card");
      if (!want.has(id)) el.remove();
    });
    pending.forEach(speakPerm);
    let index = pending.findIndex((rec) => rec.id === permFront);
    if (index < 0) index = 0;
    const front = pending[index];
    permFront = front ? front.id : "";
    [...permQueueList.children].forEach((el) => {
      if (el.getAttribute("data-perm-card") !== permFront) el.remove();
    });
    if (front) {
      // The other asks waiting from the same run (group): Allow all / Deny all answer them with this one.
      const group = front.group ? pending.filter((rec) => rec.group === front.group) : [front];
      const shown = { ...front, batch: group.length, batch_allow: group.filter((rec) => rec.id === front.id || !rec.user_only).length };
      let el = permQueueList.firstElementChild;
      const sig = permCardSignature(shown);
      if (!el || el.getAttribute("data-perm-sig") !== sig) {
        const wrap = document.createElement("template");
        wrap.innerHTML = ui.permQueueCardHtml(shown);
        const next = wrap.content.firstElementChild;
        if (el) el.replaceWith(next);
        else permQueueList.append(next);
        el = next;
      }
      if (permPending.has(front.id)) setCardBusy(front.id, true);
      const step = el.querySelector("[data-perm-step]");
      if (step) {
        step.hidden = pending.length < 2;
        const text = step.querySelector("[data-perm-step-text]");
        if (text) text.textContent = `${index + 1} of ${pending.length}`;
      }
    }
    const hasPending = pending.length > 0;
    permQueueEl.hidden = !hasPending;
    paintPermCountdowns();
    if (hasPending) startPermTick();
    else stopPermTick();
  }

    // The counters show whole seconds: wake as the soonest one turns over.
  // The bar runs on its own animation (paintPermCountdowns).
  function startPermTick() {
    if (permTick) return;
    let wait = 1000;
    for (const rec of S.permCards.values()) {
      const t = Date.parse(rec.expires_at || rec.expiresAt || "");
      if (rec.status === "pending" && Number.isFinite(t)) wait = Math.min(wait, ((t - Date.now()) % 1000 + 1000) % 1000 || 1000);
    }
    permTick = window.setTimeout(() => {
      permTick = 0;
      paintPermCountdowns();
      if (permQueueEl && !permQueueEl.hidden) startPermTick();
    }, wait + 5);
  }

    function paintPermCountdowns() {
    let anyPending = false;
    let dropped = false;
    for (const rec of [...S.permCards.values()]) {
      if (rec.status !== "pending") continue;
      const left = permLeftS(rec.expires_at || rec.expiresAt);
      if (left == null || left <= 0) {
        S.permCards.delete(rec.id);
        dropped = true;
        continue;
      }
      anyPending = true;
      const card = permQueueList && permQueueList.querySelector(`[data-perm-card="${CSS.escape(rec.id)}"]`);
      if (!card) continue;
      const expires = rec.expires_at || rec.expiresAt;
      const frac = Math.max(0, Math.min(1, left / PERM_TOTAL_S));
      const count = card.querySelector("[data-perm-count]");
      const text = fmtPermCountdown(expires);
      if (count && count.textContent !== text) count.textContent = text;
      card.style.setProperty("--perm-left", String(frac));
      card.style.setProperty("--perm-color", permUrgencyColor(card, frac));
      // The bar drains smoothly to the deadline; restarted when it moves (More time).
      const bar = card.querySelector("[data-perm-bar]");
      if (bar && bar.animate && bar._permUntil !== expires) {
        bar._permUntil = expires;
        bar._permRun?.cancel();
        // Full until the last PERM_TOTAL_S seconds, then down to empty.
        const hold = Math.max(0, left - PERM_TOTAL_S) / left;
        bar._permRun = bar.animate([{ width: `${frac * 100}%` }, { width: `${frac * 100}%`, offset: hold }, { width: "0%" }], { duration: left * 1000, easing: "linear", fill: "forwards" });
      }
      card.classList.toggle("is-low", left <= 15);
      if (left <= 15 && !permWarned.has(rec.id)) {
        permWarned.add(rec.id);
        globalThis.fuseSound?.play("permWarn", { event: true });
        globalThis.fuseAnnounce?.(`${Math.ceil(left)} seconds left to answer the permission request.`, true);
      }
    }
    if (dropped) renderPermQueue();
    else if (!anyPending) stopPermTick();
  }

    function stepPermCard(delta) {
    const pending = [...S.permCards.values()].filter(pendingForUser);
    if (pending.length < 2) return;
    const index = Math.max(0, pending.findIndex((rec) => rec.id === permFront));
    permFront = pending[(index + delta + pending.length) % pending.length].id;
    renderPermQueue();
  }

    // "More time" restarts the card's minute (the server caps how long one
  // request may be held).
  async function extendPermCard(id) {
    const thread = S.currentId;
    if (!thread || permPending.has(id)) return;
    permPending.add(id);
    setCardBusy(id, true);
    const before = S.permCards.get(id)?.expires_at;
    try {
      const data = await net.api(`/chat/threads/${encodeURIComponent(thread)}/permissions/${encodeURIComponent(id)}`, {
        method: "POST",
        body: JSON.stringify({ action: "extend" }),
      });
      // Another chat opened meanwhile: the card is not its own.
      if (data.status !== "pending" || thread !== S.currentId) return;
      permWarned.delete(id);
      upsertPermCard(data);
      globalThis.fuseAnnounce?.(data.expires_at === before ? "This request cannot be extended further." : "One more minute to answer.");
    } catch (error) {
      if (thread === S.currentId) sync.showFailure("Could not extend the request", error);
    } finally {
      permPending.delete(id);
      if (thread === S.currentId) setCardBusy(id, false);
    }
  }

    async function postPermDecision(id, action) {
    const thread = S.currentId;
    if (!thread || permPending.has(id)) return;
    permPending.add(id);
    setCardBusy(id, true);
    try {
      const data = await net.api(`/chat/threads/${encodeURIComponent(thread)}/permissions/${encodeURIComponent(id)}`, {
        method: "POST",
        body: JSON.stringify({ action }),
      });
      permSettled.add(id);
      if (thread !== S.currentId) return;
      const rec = S.permCards.get(id);
      S.permCards.delete(id);
      if (rec && rec.group && (action === "allow_all" || action === "deny_all")) {
        for (const [other, card] of S.permCards) {
          if (card.group === rec.group && (action === "deny_all" || !card.user_only)) {
            S.permCards.delete(other);
            permSettled.add(other);
          }
        }
      }
      renderPermQueue();
      if (S.permsOpen && (action === "allow_session" || action === "allow_host")) menu.refreshPerms();
    } catch (error) {
      if (thread === S.currentId) sync.showFailure("Could not send the permission decision", error);
    } finally {
      permPending.delete(id);
      if (thread === S.currentId) setCardBusy(id, false);
    }
  }

    function clearMainAgentPermCards() {
    for (const [id, rec] of S.permCards) if (!permFromSubagent(rec)) S.permCards.delete(id);
  }

    // The main agent's own turn waits on a card: the status line says so.
    function mainAgentAsking() {
    for (const rec of S.permCards.values()) if (pendingForUser(rec) && !permFromSubagent(rec) && permLeftS(rec.expires_at || rec.expiresAt) > 0) return true;
    return false;
  }

    function sweepStuckPermCards() {
    clearMainAgentPermCards();
    renderPermQueue();
  }

  return {
    acceptPermThread,
    hydratePermissionCards,
    mainAgentAsking,
    pendingForUser,
    permQueueList,
    postPermDecision,
    renderPermQueue,
    seedPendingFromServer,
    seedPendingPermCards,
    stepPermCard,
    sweepStuckPermCards,
    syncPermChip,
    syncPermQueueFromMessage,
    upsertPermCard,
    extendPermCard,
    PERM_TOTAL_S,
    fmtPermCountdown,
    permCardCopy,
    permCardSignature,
    permGrantKind,
    permGrantPath,
    permLeftS,
    permToolLabel,
  };
}

export { PERM_TOTAL_S, fmtPermCountdown, permCardCopy, permCardSignature, permGrantKind, permGrantPath, permLeftS, permToolLabel };
