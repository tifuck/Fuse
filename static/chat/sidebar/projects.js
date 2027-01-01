// Projects: rows, pickers, menus, move-to-project.
import { S } from '../state.js';
import { newSession } from '../state.js';
import { ensureArchive } from '../sync/stream.js';

function projectKey(hostId, projectId) {
  return `${hostId}:${projectId}`;
}

function projectWorkspaceDetails(info) {
  const details = [];
  if (info.host_alias) details.push("Machine: " + info.host_alias);
  if (info.remote_path) details.push("Path: " + info.remote_path);
  if (info.permission_mode) {
    const permission = { read_only: "Read-only", project: "Project-scoped" }[info.permission_mode] || info.permission_mode;
    details.push("Project policy: " + permission);
  }
  return details;
}

function groupedProjectSessions(items) {
  const byKey = new Map();
  items.forEach((item) => {
    const key = projectKey(item.host_id, item.project_id);
    if (!byKey.has(key)) {
      byKey.set(key, {
        name: item.project_name || "Project",
        host: item.host_alias || "",
        icon: { color: item.project_color, logo_url: item.project_logo_url },
        items: [],
      });
    }
    byKey.get(key).items.push(item);
  });
  return [...byKey.values()];
}

export function createProjects(ctx) {
  const { artifacts, chatApi, composer, drawer, net, overlays, panels, picker, render, spinners, sync, threads, undo } = ctx;
    // A project's folder in its own color, or its logo. Falls back to the
  // plain glyph if the shared helper failed to load.
  function projectIcon(project, size) {
    if (!window.FuseProjects) return render.historyIcons().folder;
    return window.FuseProjects.icon(project || {}, { size: size || 13, className: "chat-history-glyph" });
  }

  function projectState() {
    const bound = threads.sessionProject();
    const current = bound && projectKey(bound.host_id, bound.project_id);
    // The project list is read once; its sessions' rows are kept live. Scan
    // them once per paint, not once per project, before paging the projects.
    const running = new Set();
    const waiting = new Set();
    for (const thread of S.threads) {
      if (thread.kind !== "project") continue;
      if (spinners.threadIsRunning(thread)) running.add(projectKey(thread.host_id, thread.project_id));
      if (thread.waiting) waiting.add(projectKey(thread.host_id, thread.project_id));
    }
    return { current, running, waiting };
  }

  function projectBlock(item, { current, running, waiting } = projectState()) {
    const key = projectKey(item.host_id, item.id);
    return { type: "project", item, row: {
      on: key === current, running: running.has(key), waiting: waiting.has(key),
      archived: Boolean(item.archived && !S.showArchived),
      spin: "p-" + item.host_id + "-" + item.id,
      age: spinners.ageInfo(item),
      icon: projectIcon(item),
    } };
  }

  function projectBlocks(items, page) {
    const state = projectState();
    const shown = page(items, (item) => {
      const key = projectKey(item.host_id, item.id);
      return key === state.current || state.running.has(key) || state.waiting.has(key);
    });
    return shown.map((item) => projectBlock(item, state));
  }

    // Every project the filter can narrow to, by name, then machine. `look` is
  // the row (a project's or a session's) that holds its color and logo.
  function projectFilterOptions() {
    const seen = new Map();
    const add = (look, id, name) => {
      const key = projectKey(look.host_id, id);
      if (!seen.has(key)) seen.set(key, { key, name: name || "Project", host: look.host_alias || "", look });
    };
    S.projects.forEach((item) => { if (!item.archived) add(item, item.id, item.name); });
    S.threads.forEach((item) => { if (item.kind === "project" && item.project_id != null) add(item, item.project_id, item.project_name); });
    return [...seen.values()].sort((a, b) => a.name.localeCompare(b.name) || a.host.localeCompare(b.host));
  }

    // A filter for a project that is gone falls back to all projects. The
  // filter button stands out while the list is not the default one.
  function syncProjectFilter() {
    if (S.projectFilter && !projectFilterOptions().some(({ key }) => key === S.projectFilter)) S.projectFilter = "";
    const btn = S.root.querySelector("[data-project-filter-toggle]");
    if (btn) btn.classList.toggle("is-filtered", Boolean(S.projectFilter) || S.projectSort === "project");
  }

    // Sort and project filter: one menu behind the sidebar's filter button.
  function projectFilterMenu(anchor) {
    const set = (sort, filter) => {
      S.projectSort = sort;
      S.projectFilter = filter;
      try {
        localStorage.setItem(S.STORE_PROJECT_SORT, sort);
        localStorage.setItem(S.STORE_PROJECT_FILTER, filter);
      } catch (_) {}
      render.renderHistory();
    };
    overlays.showPop(anchor, [
      { label: "Sort", items: [
        { label: "Most recent", checked: S.projectSort !== "project", run: () => set("recent", S.projectFilter) },
        { label: "By project", checked: S.projectSort === "project", run: () => set("project", S.projectFilter) },
      ] },
      { label: "Projects", list: true, items: [
        { label: "All projects", icon: render.historyIcons().folder, checked: !S.projectFilter, run: () => set(S.projectSort, "") },
        ...projectFilterOptions().map(({ key, name, host, look }) => (
          { label: name, note: host, icon: projectIcon(look, 14), checked: S.projectFilter === key, run: () => set(S.projectSort, key) })),
      ] },
    ]);
  }

    function projectSessionList(drafts = []) {
    let items = [...drafts, ...S.threads.filter((item) => item.kind === "project")];
    if (S.projectFilter) {
      items = items.filter((item) => projectKey(item.host_id, item.project_id) === S.projectFilter);
    }
    if (S.projectSort === "project") {
      items.sort((a, b) => {
        const ka = `${a.host_alias || ""} / ${a.project_name || ""}`;
        const kb = `${b.host_alias || ""} / ${b.project_name || ""}`;
        const cmp = ka.localeCompare(kb);
        if (cmp) return cmp;
        return render.runningFirst(a, b);
      });
    } else {
      items.sort(render.runningFirst);
    }
    return items;
  }

    async function openProject(hostId, projectId) {
    if (S.sending) return;
    if (!net.requireLive()) return;
    const hid = Number(hostId);
    const pid = Number(projectId);
    const session = (item) => item.kind === "project" && Number(item.host_id) === hid && Number(item.project_id) === pid;
    let existing = S.threads.find(session);
    // An archived session reopens rather than starting a new one.
    if (!existing) {
      const nav = S.navigation;
      await ensureArchive().catch(() => {});
      if (nav !== S.navigation) return;
      existing = S.archivedThreads.find(session);
    }
    if (existing) {
      await threads.openThread(existing.id);
      return;
    }
    await threads.startProjectThread(hostId, projectId);
  }

    async function openProjectPicker() {
    if (S.sending || !window.FuseProjects) return;
    const bound = threads.sessionProject();
    const picked = await window.FuseProjects.openChooser({
      title: "Start a project session",
      current: bound ? { host_id: bound.host_id, project_id: bound.project_id } : null,
    });
    if (!picked) return;
    if (picked.created || picked.restored) await render.refreshThreads().catch(() => {});
    if (!net.requireLive()) return;
    if (S.historyMobile.matches) drawer.setHistoryOpen(false);
    await threads.startProjectThread(picked.host_id, picked.id, picked);
  }

    function resolveProjectInfo(hostId, projectId, extra) {
    const hid = Number(hostId);
    const pid = Number(projectId);
    if (!Number.isFinite(hid) || !Number.isFinite(pid)) return null;
    const native = S.projects.find((item) => Number(item.host_id) === hid && Number(item.id) === pid);
    if (native) {
      return {
        host_id: hid,
        project_id: pid,
        host_alias: native.host_alias || "",
        project_name: native.name || "Project",
        remote_path: native.remote_path || "",
        permission_mode: native.permission_mode || "",
        default_permissions: native.default_permissions || "",
        default_model: native.default_model || "",
        color: native.color || "",
        logo_url: native.logo_url || "",
      };
    }
    const host = threads.pickerHostById(hostId);
    const proj = host && (host.projects || []).find((item) => Number(item.id) === pid);
    if (host && proj) {
      return {
        host_id: hid,
        project_id: pid,
        host_alias: host.alias || "",
        project_name: proj.name || "Project",
        remote_path: proj.remote_path || "",
        permission_mode: proj.permission_mode || "",
        default_permissions: proj.default_permissions || "",
        default_model: proj.default_model || "",
        color: proj.color || "",
        logo_url: proj.logo_url || "",
      };
    }
    if (extra && (extra.id == null || Number(extra.id) === pid)) {
      return {
        host_id: hid,
        project_id: pid,
        host_alias: (host && host.alias) || extra.host_alias || "",
        project_name: extra.name || extra.project_name || "Project",
        remote_path: extra.remote_path || "",
        permission_mode: extra.permission_mode || "",
        default_permissions: extra.default_permissions || "",
        default_model: extra.default_model || "",
        color: extra.color || "",
        logo_url: extra.logo_url || "",
      };
    }
    return null;
  }

    function sidebarProject(hostId, projectId) {
    return S.projects.find((item) => Number(item.host_id) === Number(hostId) && Number(item.id) === Number(projectId));
  }

    // projects.updated (or a save in this tab) carries the projects as they
  // are now. Session rows, search hits and an unsent project session keep
  // their own copy of the project's machine, name, color and logo, so those
  // are rewritten too: the rows, the chat's project chip and choices cards
  // all show the change at once instead of after a reload.
  function acceptProjects(list, { silent = false } = {}) {
    const before = threads.sessionProject();
    S.projects = list;
    const byId = new Map(list.map((item) => [Number(item.id), item]));
    const fresh = (item) => {
      if (item.kind !== "project" || item.project_id == null) return;
      const project = byId.get(Number(item.project_id));
      if (!project) return;
      item.host_id = project.host_id;
      item.host_alias = project.host_alias || "";
      item.project_name = project.name || "";
      item.project_color = project.color || "";
      item.project_logo_url = project.logo_url || "";
    };
    [S.threads, S.archivedThreads, S.searchThreads, S.searchArchived].forEach((items) => items.forEach(fresh));
    S.searchProjects = S.searchProjects.filter((item) => byId.has(Number(item.id))).map((item) => byId.get(Number(item.id)));
    const pending = S.pendingProject && byId.get(Number(S.pendingProject.project_id));
    if (pending) {
      S.pendingProject = { ...S.pendingProject, host_id: pending.host_id, host_alias: pending.host_alias || "",
        project_name: pending.name, remote_path: pending.remote_path, permission_mode: pending.permission_mode,
        color: pending.color, logo_url: pending.logo_url };
    }
    composer.moveProjectDrafts();
    const after = threads.sessionProject();
    if (before && after && (String(before.host_id) !== String(after.host_id) || before.remote_path !== after.remote_path)) {
      composer.refreshProjectListing();
    }
    if (silent) return;
    threads.syncTitle();
    render.renderHistory();
    artifacts.refreshChoices();
  }

    function boundTo(hostId, projectId) {
    const bound = threads.sessionProject();
    return Boolean(bound && Number(bound.host_id) === Number(hostId) && Number(bound.project_id) === Number(projectId));
  }

    async function editProject(hostId, projectId) {
    if (!window.FuseProjects) return;
    const item = sidebarProject(hostId, projectId);
    const saved = await window.FuseProjects.openEditor({
      hostId,
      project: item
        ? { ...item, host_id: Number(hostId) }
        : { id: Number(projectId), host_id: Number(hostId), name: "Project", remote_path: "" },
    });
    if (!saved) return;
    const listed = sidebarProject(hostId, projectId);
    if (listed) {
      const patch = {
        host_id: saved.host_id, host_alias: saved.host_alias, name: saved.name,
        remote_path: saved.remote_path, permission_mode: saved.permission_mode,
        default_permissions: saved.default_permissions, color: saved.color, logo_url: saved.logo_url,
      };
      acceptProjects(S.projects.map((p) => (p === listed ? { ...p, ...patch } : p)));
    } else if (S.pendingProject && boundTo(hostId, projectId)) {
      const before = S.pendingProject;
      S.pendingProject = { ...S.pendingProject, host_id: saved.host_id, host_alias: saved.host_alias,
        project_name: saved.name, remote_path: saved.remote_path,
        permission_mode: saved.permission_mode, color: saved.color, logo_url: saved.logo_url };
      if (String(before.host_id) !== String(S.pendingProject.host_id) || before.remote_path !== S.pendingProject.remote_path) {
        composer.moveProjectDrafts();
        composer.refreshProjectListing();
      }
    }
    await render.refreshThreads();
  }

    function projectMenu(anchor, key, at) {
    const [hostId, projectId] = String(key || "").split(":");
    const item = sidebarProject(hostId, projectId);
    if (!item || !net.requireLive()) return;
    const items = [
      {
        label: "New session",
        run: async () => {
          if (S.historyMobile.matches) drawer.setHistoryOpen(false);
          await threads.startProjectThread(hostId, projectId, item);
        },
      },
      { label: "Project settings", run: () => editProject(hostId, projectId) },
      {
        label: item.archived ? "Unarchive project" : "Archive project",
        run: async () => {
          await net.api(`/hosts/${hostId}/projects/${projectId}`, {
            method: "PATCH",
            body: JSON.stringify({ archived: !item.archived }),
          });
          if (!item.archived && boundTo(hostId, projectId)) chatApi.clearChatState({ keepList: true });
          await render.refreshThreads();
        },
      },
      {
        label: "Delete project",
        danger: true,
        run: async () => {
          const n = Number(item.sessions || 0);
          const what = n ? ` and its ${n === 1 ? "chat" : n + " chats"}` : "";
          const ok = await undo.askConfirm(
            `Delete project “${item.name || "Project"}”${what}? The folder on ${item.host_alias || "the machine"} is not touched. This cannot be undone.`,
            { confirmLabel: "Delete", danger: true }
          );
          if (!ok) return;
          await net.api(`/hosts/${hostId}/projects/${projectId}?sessions=delete`, { method: "DELETE" });
          if (boundTo(hostId, projectId)) chatApi.clearChatState({ keepList: true });
          await render.refreshThreads();
        },
      },
    ];
    overlays.showPop(anchor, items, at);
  }

    async function moveToProject(id) {
    const thread = threads.threadById(id);
    if (!thread || !window.FuseProjects) return;
    const picked = await window.FuseProjects.openChooser({
      title: "Move to project",
      pickLabel: "Move here",
      current: thread.kind === "project" && thread.project_id != null
        ? { host_id: thread.host_id, project_id: thread.project_id } : null,
    });
    if (!picked || !net.requireLive()) return;
    if (thread.kind === "project" && Number(thread.host_id) === Number(picked.host_id)
        && Number(thread.project_id) === Number(picked.id)) return;
    const nav = S.navigation;
    await sync.flushPending();
    const latest = threads.threadById(id) || thread;
    const updated = await net.api("/chat/threads/" + id + "/project", {
      method: "POST",
      body: JSON.stringify({
        host_id: picked.host_id,
        project_id: picked.id,
        expected_revision: latest.revision,
        command_id: newSession(),
      }),
    });
    if (id === S.currentId) S.serverRevision = Math.max(S.serverRevision, updated.revision);
    threads.upsertLocal(updated);
    render.renderHistory();
    picker.setHint(`Moved to ${picked.name || "the project"}. The next turn runs in ${picked.remote_path || "its folder"}.`);
    await render.refreshThreads();
    if (nav === S.navigation && id === S.currentId) {
      threads.syncTitle();
      composer.syncComposer();
      composer.refreshProjectListing();
      panels.refreshProjectAgents(true);
      sync.reconcileThread().catch(sync.syncFailure);
    }
  }

  return {
    acceptProjects,
    editProject,
    projectFilterMenu,
    syncProjectFilter,
    moveToProject,
    openProject,
    openProjectPicker,
    projectIcon,
    projectMenu,
    projectBlock,
    projectBlocks,
    projectSessionList,
    resolveProjectInfo,
    sidebarProject,
    groupedProjectSessions,
    projectKey,
    projectWorkspaceDetails,
  };
}

export { groupedProjectSessions, projectKey, projectWorkspaceDetails };
