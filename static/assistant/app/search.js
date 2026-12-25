import { api } from "./net.js";
import { CHAT_ID, chatUrl, esc } from "./md.js";
import { ICONS } from "./cards.js";
import { sep } from "../../chat/sep.js";

const ROLES = { user: "You", assistant: "Final answer", tool: "Tool call" };

export function createSearch(root, projects, attach) {
  const dialog = document.createElement("dialog");
  dialog.className = "as-sheet as-search";
  dialog.setAttribute("aria-labelledby", "as-search-title");
  dialog.innerHTML = '<div class="as-sheet-in"><header class="as-sheet-head"><h2 id="as-search-title">Search chats</h2>' +
    '<button class="as-ib" aria-label="Close search" data-close>' + ICONS.x + '</button></header>' +
    '<form class="as-find"><div><input type="search" placeholder="Find a message…" aria-label="Message text" maxlength="200" required autofocus>' +
    '<button type="submit" class="as-act is-pri">Search</button></div>' +
    '<div><select aria-label="Who said it" name="role"><option value="both">You + final answers</option>' +
    Object.entries(ROLES).map(([k, v]) => '<option value="' + k + '">' + (k === 'user' ? v : v + 's') + ' only</option>').join("") +
    '</select><select aria-label="Project" name="project"><option value="">All chats &amp; projects</option>' +
    '<option value="standalone">Outside projects</option>' + projects.map((p) =>
      '<option value="' + esc(p.id) + '">' + esc(p.name) + '</option>').join("") + '</select></div>' +
    '<label><input type="checkbox" name="archived"> Include archived chats</label></form>' +
    '<div class="as-sheet-body"><p role="status"></p><div data-results></div>' +
    '<button class="as-act" data-more hidden>Search older messages</button></div></div>';
  root.append(dialog);
  const $ = (s) => dialog.querySelector(s);
  const form = $("form"), query = $("input"), status = $('[role="status"]'), results = $("[data-results]"), more = $("[data-more]");
  let version = 0, cursor, matches, limited;
  function reset() {
    version++;
    cursor = null;
    matches = [];
    limited = 0;
    results.replaceChildren();
    more.hidden = true;
    status.textContent = "Search chats your assistant can read. The search doesn’t send a message.";
  }
  async function search(next = false) {
    if (!next) reset();
    if (!query.value.trim()) return query.focus();
    const token = ++version;
    const { role, project, archived } = form.elements;
    const body = { query: query.value.trim(), role: role.value, archived: archived.checked };
    if (project.value) body.project = project.value;
    if (cursor) body.cursor = cursor;
    status.textContent = "Searching…";
    more.hidden = true;
    try {
      const page = await api("/assistant/search", { method: "POST", body });
      if (token !== version) return;
      cursor = page.next_cursor;
      limited += page.limited || 0;
      for (const hit of page.matches) {
        if (!CHAT_ID.test(hit.chat)) continue;
        const n = matches.push(hit) - 1;
        const card = document.createElement("article");
        const at = Date.parse(hit.at);
        const date = Number.isFinite(at) ? new Date(at).toLocaleDateString() : "";
        const url = chatUrl(hit.chat) + "&message=" + encodeURIComponent(hit.message_id);
        card.innerHTML = '<a href="' + esc(url) + '">' + esc([hit.project_name, hit.title || "New chat"].filter(Boolean).join(" / ")) + ' ' + ICONS.open + '</a>' +
          '<small>' + esc([ROLES[hit.role], date, hit.archived && "Archived"].filter(Boolean).join(sep())) + '</small>' +
          '<p dir="auto">' + esc(hit.text) + '</p><button class="as-act is-ghost" data-use="' + n + '">Use as context</button>';
        results.append(card);
      }
      status.textContent = matches.length + (matches.length === 1 ? " match" : " matches") +
        (cursor ? " so far" : "") + (limited ? sep(". ") + "Partial coverage. Some messages could not be searched." : "");
      more.hidden = !cursor;
    } catch (error) {
      if (token !== version) return;
      status.textContent = error.message;
      more.hidden = !cursor;
    }
  }
  form.onsubmit = (event) => { event.preventDefault(); search(); };
  query.oninput = reset;
  form.onchange = (event) => { if (event.target !== query) search(); };
  more.onclick = () => search(true);
  dialog.onclick = (event) => {
    if (event.target === dialog || event.target.closest("[data-close]")) return dialog.close();
    const button = event.target.closest("[data-use]");
    if (!button) return;
    const hit = matches[Number(button.dataset.use)];
    dialog.close();
    attach(hit);
  };
  dialog.onclose = reset;
  reset();
  return () => { dialog.showModal(); query.select(); };
}
