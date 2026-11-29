import { render } from "../avatar/render.js";

// Shell: the page (docs/assistant.md › Page) replaces this.
const root = document.querySelector("[data-assistant]");
const config = JSON.parse(document.getElementById("assistant-config").textContent);
root.innerHTML = '<div class="assistant-shell"><span class="assistant-avatar">' + render(config.profile.avatar, "idle", { uid: "shell" }) + "</span><b></b></div>";
root.querySelector("b").textContent = config.profile.name;
