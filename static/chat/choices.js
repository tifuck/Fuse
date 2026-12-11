// Choices artifacts (app/artifact_choices.js): options for the user's own
// Fuse settings, each option with its own Use this button. The page only
// says which option was clicked: the options themselves come from the server
// (GET /a/<id>/choices, checked when the model wrote them), Fuse's confirm
// dialog shows what will change, and the change goes through the same route
// the setting's own form uses. A page can never pick what gets changed.
import { S, newSession } from './state.js';
import { ensureArchive } from './sync/stream.js';

const FIELDS = new Set(["backdrop", "project_logo", "folder_color", "project_name", "chat_title", "avatar"]);
const FAILED = {
  backdrop: "Could not save the backdrop",
  project_logo: "Could not change the logo",
  folder_color: "Could not change the folder color",
  project_name: "Could not rename the project",
  chat_title: "Could not rename the chat",
  avatar: "Could not change your assistant's look",
};
const ARROW = '<svg class="confirm-media-to" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path d="M3 8h9M8.5 4.5 12 8l-3.5 3.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';

function svgUrl(svg) {
  return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
}

// Fuse's confirm media: what the project shows now, an arrow, what it would show.
function swap(fromHtml, toHtml) {
  const holder = document.createElement("div");
  holder.innerHTML = fromHtml + ARROW + toHtml;
  const out = document.createDocumentFragment();
  out.append(...holder.childNodes);
  return out;
}

export function createChoices(ctx) {
  const { net, hint, showFailure, saveBackdrop, shows, upsertLocal, acceptProjects } = ctx;
  const specs = new Map();
  // "id:version:field" -> the option applied from that version in this page
  // (another version may list other options).
  const applied = new Map();
  const logos = new Map();
  // Frames that said hello, so a change refreshes every card showing it.
  const frames = new Map();
  let busy = false;
  // The assistant's profile, for the look cards and the confirm's before:
  // loaded once per page, then replaced by what a PUT returns and by every
  // assistant.updated (static/chat/assistant.js sends it on as
  // fuse:assistant-profile).
  let assistant = null;

  function load(id, version) {
    const key = `${id}:${version || ""}`;
    if (!specs.has(key)) {
      const query = version ? `?v=${encodeURIComponent(version)}` : "";
      const pending = net.api(`/a/${encodeURIComponent(id)}/choices${query}`);
      pending.catch(() => specs.delete(key));
      specs.set(key, pending);
    }
    return specs.get(key);
  }

  function projectOf(spec) {
    const ref = spec && spec.project;
    if (!ref) return null;
    return (S.projects || []).find((item) => Number(item.id) === Number(ref.id)) || null;
  }

  function threadOf(spec) {
    if (!spec || !spec.chat) return null;
    return S.threads.concat(S.archivedThreads || []).find((item) => item.id === spec.chat) || null;
  }

  // A chat not in the active list may be archived: the archive list loads first.
  async function findThread(spec) {
    const found = threadOf(spec);
    if (found || !spec?.chat) return found;
    await ensureArchive().catch(() => {});
    return threadOf(spec);
  }

  // The card is an opaque page with no access to /projects: it gets the
  // current logo as a data: URL.
  function logoData(url) {
    if (!url) return Promise.resolve("");
    if (!logos.has(url)) {
      logos.set(url, fetch(url, { credentials: "same-origin" })
        .then((res) => (res.ok ? res.blob() : null))
        .then((blob) => blob && new Promise((resolve) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ""));
          reader.onerror = () => resolve("");
          reader.readAsDataURL(blob);
        }))
        .catch(() => "")
        .then((data) => {
          // A failed load is asked again next time.
          if (!data) logos.delete(url);
          return data || "";
        }));
    }
    return logos.get(url);
  }

  function assistantProfile() {
    if (!assistant) {
      assistant = net.api("/assistant/state").then((data) => data.profile);
      assistant.catch(() => { assistant = null; });
    }
    return assistant;
  }

  async function stateFor(id, version, spec) {
    const state = { applied: {} };
    FIELDS.forEach((field) => {
      const index = applied.get(`${id}:${version || ""}:${field}`);
      if (index != null) state.applied[field] = index;
    });
    if (spec.project) {
      const project = projectOf(spec);
      state.project = project
        ? { name: project.name, color: window.FuseProjects?.colorFor(project) || "", logo: (await logoData(project.logo_url)) || "" }
        : { name: spec.project.name, missing: true };
    }
    if (spec.chat) {
      const thread = await findThread(spec);
      state.chat = thread ? { title: thread.title || "", current: thread.id === S.currentId } : { missing: true };
    }
    if (spec.avatar) {
      const profile = await assistantProfile().catch(() => null);
      if (profile) state.assistant = { name: profile.name || "", avatar: profile.avatar };
    }
    return state;
  }

  // A frame keeps its window when it loads another page (the pane opening
  // another artifact): only a frame still showing this one hears about it.
  function showing(source, id, version) {
    const now = shows(source);
    return Boolean(now) && now.id === id && `${now.version || ""}` === `${version || ""}`;
  }

  async function post(source, id, version) {
    let state;
    try {
      const spec = await load(id, version);
      state = await stateFor(id, version, spec);
    } catch (_) {
      state = { unavailable: true };
    }
    if (showing(source, id, version)) source.postMessage({ fuseArtifact: 1, type: "choices-state", state }, "*");
  }

  function refresh() {
    frames.forEach((info, source) => {
      if (source.closed || !showing(source, info.id, info.version)) frames.delete(source);
      else post(source, info.id, info.version);
    });
  }

  function needProject(spec) {
    const project = projectOf(spec);
    if (!project) throw new Error("That project is no longer in your projects.");
    return project;
  }

  // The saved project, into the list and every row showing it at once;
  // projects.updated brings the same.
  // S.projects may have been replaced while the confirm was open.
  function keep(saved) {
    const project = saved && (S.projects || []).find((item) => Number(item.id) === Number(saved.id));
    if (!project) return;
    Object.assign(project, { name: saved.name, color: saved.color, logo_url: saved.logo_url });
    acceptProjects(S.projects);
  }

  async function patchProject(project, body) {
    keep(await net.api(`/hosts/${project.host_id}/projects/${project.id}`, { method: "PATCH", body: JSON.stringify(body) }));
  }

  const apply = {
    async backdrop(spec, option) {
      return Boolean(await saveBackdrop({ name: option.name, scheme: option.scheme, html: option.html }));
    },
    async project_logo(spec, option) {
      const project = needProject(spec);
      const src = svgUrl(option.svg);
      const media = swap(window.FuseProjects.icon(project, { size: 48 }), `<img src="${src}" width="48" height="48" alt="">`);
      if (!(await window.fuseConfirm(`Use “${option.name}” as the logo for ${project.name}?`, { confirmLabel: "Use logo", media, focusYes: false }))) return false;
      const data = await window.FuseProjects.rasterLogoUrl(src);
      keep(await net.api(`/hosts/${project.host_id}/projects/${project.id}/logo`, { method: "PUT", body: JSON.stringify({ data }) }));
      hint(`${project.name} now uses the “${option.name}” logo.`);
      return true;
    },
    async folder_color(spec, option) {
      const project = needProject(spec);
      const icon = (color) => window.FuseProjects.icon({ color }, { size: 48 });
      const media = swap(icon(window.FuseProjects.colorFor(project)), icon(option.color));
      const note = project.logo_url ? "\n\nIts logo shows in place of the folder until you remove it." : "";
      if (!(await window.fuseConfirm(`Use “${option.name}” as the folder color for ${project.name}?${note}`, { confirmLabel: "Use color", media, focusYes: false }))) return false;
      await patchProject(project, { color: option.color });
      hint(`${project.name}'s folder is now ${option.name}.`);
      return true;
    },
    async project_name(spec, option) {
      const project = needProject(spec);
      if (!(await window.fuseConfirm(`Rename the project “${project.name}” to “${option}”?`, { confirmLabel: "Rename project", focusYes: false }))) return false;
      await patchProject(project, { name: option });
      hint(`Renamed the project to “${option}”.`);
      return true;
    },
    async chat_title(spec, option) {
      const thread = await findThread(spec);
      if (!thread) throw new Error("That chat is no longer in your chats.");
      const question = thread.id === S.currentId ? `Rename this chat to “${option}”?` : `Rename the chat “${thread.title}” to “${option}”?`;
      if (!(await window.fuseConfirm(question, { confirmLabel: "Rename chat", focusYes: false }))) return false;
      const updated = await net.api("/chat/threads/" + encodeURIComponent(thread.id), {
        method: "PATCH",
        body: JSON.stringify({ title: option, command_id: newSession() }),
      });
      if (thread.id === S.currentId) S.serverRevision = Math.max(S.serverRevision, updated.revision);
      upsertLocal(updated);
      hint(`Renamed the chat to “${option}”.`);
      return true;
    },
    async avatar(spec, option) {
      const [{ render }, profile] = await Promise.all([import("../assistant/avatar/render.js"), assistantProfile()]);
      const look = (avatar, uid) => render(avatar, "idle", { uid }).replace("<svg ", '<svg width="48" height="48" ');
      const media = swap(look(profile.avatar, "choice-before"), look(option.spec, "choice-after"));
      if (!(await window.fuseConfirm(`Use “${option.name}” as the look for ${profile.name}?`, { confirmLabel: "Use look", media, focusYes: false }))) return false;
      // The server's copy of the option (load), never the page's; the PUT
      // checks it again and announces it as assistant.updated.
      const saved = await net.api("/assistant/avatar", { method: "PUT", body: JSON.stringify(option.spec) });
      assistant = Promise.resolve(saved.profile);
      hint(`${saved.profile.name} now has the “${option.name}” look.`);
      return true;
    },
  };

  async function choose(id, version, field, index) {
    if (busy || !FIELDS.has(field) || !Number.isInteger(index)) return;
    if (net.requireLive()) {
      busy = true;
      try {
        const spec = await load(id, version);
        const option = Array.isArray(spec[field]) ? spec[field][index] : null;
        if (option != null && (await apply[field](spec, option))) applied.set(`${id}:${version || ""}:${field}`, index);
      } catch (error) {
        showFailure(FAILED[field], error);
      } finally {
        busy = false;
      }
    }
    // Every card, also the one clicked, learns the new state (and that the
    // click is settled) whatever happened.
    refresh();
  }

  // From artifacts.js, for a message from an inline or pane frame showing
  // artifact id at version. clicked: the page had a real click.
  function onMessage(source, id, version, data, clicked) {
    if (!source || !id) return;
    if (data.type === "choices-hello") {
      frames.set(source, { id, version });
      post(source, id, version);
    } else if (data.type === "choose" && clicked) {
      frames.set(source, { id, version });
      choose(id, version, String(data.field || ""), Number(data.index));
    } else if (data.type === "choose") {
      post(source, id, version);
    }
  }

  globalThis.document?.addEventListener("fuse:assistant-profile", (event) => {
    assistant = Promise.resolve(event.detail);
    refresh();
  });

  return { onMessage, refresh };
}
