/* ankacloud web client.
 *
 * One module, three layers:
 *   core      – state, API, formatting, toasts, modal, router
 *   sidebar   – projects → threads navigation
 *   views     – thread conversation + settings pages
 *
 * Everything is rendered from a small `render()` per surface; the thread view
 * also applies a live event stream on top of its initial replay.
 */
"use strict";

const $ = (id) => document.getElementById(id);
const PAGE_SIZE = 50;
const HOME_ID = "home";
// The home session's display name. The id, routes and API keep "home".
const HOME_NAME = "Anka";
// Thread history is replayed from a window of recent events; "Show earlier"
// prepends the rest, so opening a long thread does not render thousands of
// nodes before the first paint.
const HISTORY_TURNS = 40;
// Attached images per message; the server enforces the same limits
// (ankacloud/attachments.py: MAX_ATTACHMENTS / MAX_IMAGE_BYTES).
const MAX_IMAGES = 4;
const MAX_IMAGE_BYTES = 8 * 1024 * 1024;
const ALLOWED_IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);

const state = {
  threads: [], home: null, projects: [], providers: [], github: null, skills: [], mcpServers: [], bindingMode: null,
  pendingImages: [],
  board: [],
  loaded: PAGE_SIZE, showArchived: localStorage.getItem("ankacloud.showArchived") === "1", query: "",
  collapsed: new Set(JSON.parse(localStorage.getItem("ankacloud.collapsed") || "[]")),
  currentId: null, currentThread: null,
  running: false, sending: false, turn: null, toolGroup: null, lastBubble: null, lastSeq: 0, es: null,
  scrolledAt: 0, settledAt: 0,
  replayBefore: null, rendered: new Set(),
  // How the sidebar lists threads: grouped under each project, or a flat
  // list that names the project on every row. Remembered per browser.
  sideView: localStorage.getItem("ankacloud.sideView") === "flat" ? "flat" : "grouped",
  route: { name: "threads", section: "general" },
};

/* ---------------- token ---------------- */
let token = localStorage.getItem("ANKACLOUD_WEB_TOKEN");
if (token === "-") token = "";
const headers = token ? { Authorization: "Bearer " + token } : {};

/* ---------------- utils ---------------- */
function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function relTime(ts) {
  if (!ts) return "";
  const s = Date.now() / 1000 - ts;
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.max(1, Math.floor(s / 60))}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  if (s < 86400 * 7) return `${Math.floor(s / 86400)}d ago`;
  return new Date(ts * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function fmtBytes(n) {
  if (n == null) return "—";
  if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + " MB";
  if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
  return n + " B";
}

const isExternalHref = (href) => {
  const h = (href || "").trim();
  return !!h && !h.startsWith("#") && !/^mailto:/i.test(h);
};

/* ---------------- markdown ---------------- */
if (window.marked && marked.use) {
  const defaultRenderer = new marked.Renderer();
  marked.use({
    renderer: {
      link(href, title, text) {
        const html = defaultRenderer.link(href, title, text);
        if (!isExternalHref(href)) return html;
        return html.replace(/^<a /, '<a target="_blank" rel="noopener noreferrer" ');
      },
    },
  });
}

function renderMarkdown(text) {
  let html = null;
  if (window.marked) {
    try { html = marked.parse(text); } catch { html = null; }
  }
  if (!html) return `<span style="white-space:pre-wrap">${escapeHtml(text)}</span>`;
  const box = document.createElement("div");
  box.innerHTML = html;
  // sanitize: drop scripts/embeds/event handlers/javascript: urls
  box.querySelectorAll("script,iframe,embed,object,link,meta").forEach((n) => n.remove());
  box.querySelectorAll("*").forEach((n) => {
    for (const a of [...n.attributes]) {
      if (a.name.startsWith("on")) n.removeAttribute(a.name);
      if ((a.name === "href" || a.name === "src") && a.value.trim().toLowerCase().startsWith("javascript:"))
        n.removeAttribute(a.name);
    }
  });
  box.querySelectorAll("a[href]").forEach((a) => {
    if (!isExternalHref(a.getAttribute("href"))) return;
    a.setAttribute("target", "_blank");
    a.setAttribute("rel", "noopener noreferrer");
  });
  return box.innerHTML;
}

/* ---------------- toast ---------------- */
function toast(msg, kind = "") {
  const host = $("toast");
  const el = document.createElement("div");
  el.className = "toast" + (kind === "error" ? " error" : "");
  el.innerHTML = icon(kind === "error" ? "alert" : "check") + `<span>${escapeHtml(msg)}</span>`;
  host.appendChild(el);
  setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .2s"; }, 3200);
  setTimeout(() => el.remove(), 3500);
}

/* ---------------- icons (inline SVG, 24px grid) ---------------- */
const ICONS = {
  plus: '<path d="M12 5v14M5 12h14"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>',
  settings: '<circle cx="12" cy="12" r="3.1"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.9.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.9 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.9l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.9.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.9-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.9V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
  home: '<path d="M4 11l8-6.5 8 6.5"/><path d="M6.5 9.5V19h11V9.5"/>',
  more: '<circle cx="6" cy="12" r="1.4"/><circle cx="12" cy="12" r="1.4"/><circle cx="18" cy="12" r="1.4"/>',
  caret: '<path d="M9 6l6 6-6 6"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2.5"/><path d="M5 15V6.5A1.5 1.5 0 0 1 6.5 5H15"/>',
  check: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
  alert: '<path d="M12 8v5"/><circle cx="12" cy="16.5" r=".6" fill="currentColor"/><path d="M10.3 4.6L3.2 17.4A1.9 1.9 0 0 0 4.9 20h14.2a1.9 1.9 0 0 0 1.7-2.6L13.7 4.6a1.9 1.9 0 0 0-3.4 0z"/>',
  info: '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5"/><circle cx="12" cy="8" r=".6" fill="currentColor"/>',
  send: '<path d="M12 19V5M6 11l6-6 6 6"/>',
  bell: '<path d="M6.5 10a5.5 5.5 0 0 1 11 0c0 4 1.5 5.5 1.5 5.5H5S6.5 14 6.5 10z"/><path d="M10 19a2 2 0 0 0 4 0"/>',
  pencil: '<path d="M15.5 4.5l4 4L8 20H4v-4z"/>',
  trash: '<path d="M4.5 7h15M9.5 7V4.5h5V7M6.5 7l1 13h9l1-13"/>',
  archive: '<rect x="3.5" y="4.5" width="17" height="4" rx="1.2"/><path d="M5.5 8.5V19h13V8.5M10 12h4"/>',
  skills: '<path d="M12 3.5l2.2 4.6 5 .7-3.6 3.5.9 5-4.5-2.4-4.5 2.4.9-5L4.8 8.8l5-.7z"/>',
  close: '<path d="M6 6l12 12M18 6L6 18"/>',
  repo: '<path d="M6.5 3.5h11a1 1 0 0 1 1 1v16l-6.5-3.5-6.5 3.5v-16a1 1 0 0 1 1-1z"/>',
  key: '<circle cx="8" cy="15" r="3.5"/><path d="M10.5 12.5L19 4M16 7l2.5 2.5M13.5 9.5L16 12"/>',
  cube: '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z"/><path d="M4 7.5l8 4.5 8-4.5M12 12v9"/>',
  box: '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z"/><path d="M4 7.5l8 4.5 8-4.5M12 12v9M12 3v9M12 21v-9"/>',
  plug: '<path d="M9 3.5v5M15 3.5v5M6.5 8.5h11v3.5a5.5 5.5 0 0 1-11 0z"/><path d="M12 17.5v3"/>',
  brain: '<path d="M9.5 4.5a3 3 0 0 0-3 3 3 3 0 0 0-1.5 5.6A3 3 0 0 0 7 18.5a2.8 2.8 0 0 0 2.5 1.5V4.5z"/><path d="M14.5 4.5a3 3 0 0 1 3 3 3 3 0 0 1 1.5 5.6A3 3 0 0 1 17 18.5a2.8 2.8 0 0 1-2.5 1.5V4.5z"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6l1.4 1.4M17 17l1.4 1.4M18.4 5.6L17 7M7 17l-1.4 1.4"/>',
  moon: '<path d="M19 14.5A7.5 7.5 0 0 1 9.5 5a7.5 7.5 0 1 0 9.5 9.5z"/>',
  monitor: '<rect x="3.5" y="5" width="17" height="11" rx="1.6"/><path d="M9 20h6M12 16v4"/>',
  reset: '<path d="M4.5 12a7.5 7.5 0 1 0 2.2-5.3"/><path d="M4.5 4.5V9H9"/>',
  stop: '<rect x="7" y="7" width="10" height="10" rx="1.6"/>',
  list: '<path d="M8.5 6.5h11M8.5 12h11M8.5 17.5h11"/><circle cx="4.6" cy="6.5" r="1.1" fill="currentColor" stroke="none"/><circle cx="4.6" cy="12" r="1.1" fill="currentColor" stroke="none"/><circle cx="4.6" cy="17.5" r="1.1" fill="currentColor" stroke="none"/>',
  menu: '<path d="M4.5 7h15M4.5 12h15M4.5 17h15"/>',
  folder: '<path d="M3.5 7.5a1.5 1.5 0 0 1 1.5-1.5h4l2 2h8a1.5 1.5 0 0 1 1.5 1.5v8a1.5 1.5 0 0 1-1.5 1.5H5a1.5 1.5 0 0 1-1.5-1.5z"/>',
  external: '<path d="M14 4.5h5.5V10M19.5 4.5L11 13M9 5.5H6a1.5 1.5 0 0 0-1.5 1.5v11A1.5 1.5 0 0 0 6 19.5h11a1.5 1.5 0 0 0 1.5-1.5v-3"/>',
  github: '<path d="M9 19.5c-4 1.2-4-2-5.5-2.5M15 21v-3.3a2.9 2.9 0 0 0-.8-2.2c2.7-.3 5.5-1.3 5.5-6a4.7 4.7 0 0 0-1.3-3.2 4.4 4.4 0 0 0-.1-3.3s-1-.3-3.4 1.3a11.6 11.6 0 0 0-6 0C6.5 2.7 5.5 3 5.5 3a4.4 4.4 0 0 0-.1 3.3A4.7 4.7 0 0 0 4.1 9.5c0 4.7 2.8 5.7 5.5 6a2.9 2.9 0 0 0-.8 2.2V21"/>',
};
function icon(name, cls = "") {
  return `<svg viewBox="0 0 24 24" aria-hidden="true" class="${cls}">${ICONS[name] || ""}</svg>`;
}

/* ---------------- api ---------------- */
async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { "Content-Type": "application/json", ...headers } });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch {}
    const err = new Error(detail);
    err.status = res.status;
    if (res.status === 401) promptForToken();
    throw err;
  }
  return res.json();
}

async function loadProjects() {
  try { state.projects = (await api("/api/projects")).projects; } catch { state.projects = []; }
  return state.projects;
}
async function loadProviders() {
  try { state.providers = (await api("/api/providers")).providers; } catch { state.providers = []; }
  return state.providers;
}
async function loadMcpServers() {
  try { state.mcpServers = (await api("/api/mcp/servers")).servers; } catch { state.mcpServers = []; }
  return state.mcpServers;
}
async function loadSandboxProviders() {
  try { state.sandboxProviders = (await api("/api/sandbox-providers")).providers; }
  catch { state.sandboxProviders = []; }
  return state.sandboxProviders;
}
async function loadSkills() {
  try {
    const data = await api("/api/skills");
    state.skills = data.skills || [];
    state.bindingMode = data.binding || { default_bind: false, default_bind_max: 0 };
  } catch { state.skills = []; state.bindingMode = null; }
  return state.skills;
}

/* ---------------- clipboard ---------------- */
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; }
  catch {
    try {
      const ta = document.createElement("textarea");
      ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      const ok = document.execCommand("copy"); ta.remove(); return ok;
    } catch { return false; }
  }
}

/* ---------------- modal ---------------- */
/* Resolves: input mode → string | null, select mode → the selected option's
   value | null, confirm mode → true | null. Select options are `{value,label}`
   objects (plain strings also work); the value, never the option object, is
   what callers pass on to the API (project_id, …). */
function showModal({ title, body, input, select, selected, extra, options, okText, okClass }) {
  return new Promise((resolve) => {
    const ov = $("modal-overlay"), inp = $("modal-input"), sel = $("modal-select"), ex = $("modal-extra");
    $("modal-title").textContent = title;
    const optionHtml = (options || []).map((o) => {
      const opt = typeof o === "string" ? { value: o, label: o } : o;
      return `<label class="extra-option"><input type="checkbox" value="${escapeHtml(opt.value)}"${opt.checked ? " checked" : ""}>` +
             `<span>${escapeHtml(opt.label)}</span>` +
             (opt.desc ? `<span class="desc">${escapeHtml(opt.desc)}</span>` : "") + `</label>`;
    }).join("");
    ex.innerHTML = (extra
      ? `<div class="extra-label">${escapeHtml(extra.label)}</div>` +
        extra.options.map((o) => {
          const opt = typeof o === "string" ? { value: o, label: o } : o;
          return `<label><input type="checkbox" value="${escapeHtml(opt.value)}"${opt.checked ? " checked" : ""}>` +
                 `<span>${escapeHtml(opt.label)}</span>` +
                 (opt.desc ? `<span class="desc">${escapeHtml(opt.desc)}</span>` : "") + `</label>`;
        }).join("")
      : "") + optionHtml;
    const isInput = input !== undefined;
    const isSelect = !isInput && select !== undefined;
    const b = $("modal-body");
    b.textContent = "";
    if (body && typeof body === "object") b.appendChild(body);
    else b.textContent = body || "";
    b.hidden = isInput || isSelect;
    inp.hidden = !isInput;
    sel.hidden = !isSelect;
    if (isInput) inp.value = input;
    if (isSelect) {
      sel.innerHTML = select.map((o) => {
        const opt = typeof o === "string" ? { value: o, label: o } : o;
        return `<option value="${escapeHtml(opt.value)}">${escapeHtml(opt.label)}</option>`;
      }).join("");
      if (selected != null) sel.value = String(selected);
    }
    const ok = $("modal-ok");
    ok.textContent = okText || "OK";
    ok.className = "btn " + (okClass === "danger" ? "btn-danger" : "btn-primary");
    ov.hidden = false;
    const close = (result) => {
      ov.hidden = true;
      document.removeEventListener("keydown", onKey, true);
      ov.onclick = null;
      resolve(result);
    };
    const onKey = (e) => {
      if (e.key === "Escape") { e.stopPropagation(); e.preventDefault(); close(null); }
    };
    document.addEventListener("keydown", onKey, true);
    $("modal-cancel").onclick = () => close(null);
    ov.onclick = (e) => { if (e.target === ov) close(null); };
    ok.onclick = () => close(isInput ? inp.value : isSelect ? sel.value : true);
    const onEnter = (e) => {
      if (e.isComposing || e.keyCode === 229) return;  // IME composing Enter
      if (e.key === "Enter") { e.preventDefault(); ok.click(); }
    };
    inp.onkeydown = onEnter;
    sel.onkeydown = onEnter;
    setTimeout(() => {
      if (isInput) { inp.focus(); inp.select(); }
      else if (isSelect) sel.focus();
      else ok.focus();
    }, 0);
  });
}

/* ---------------- floating menu ---------------- */
function closeMenu() { const m = $("ctxmenu"); m.hidden = true; m.innerHTML = ""; }

/* items: { label, icon, act, danger } | { sep: true } | { label, heading: true } */
function openMenu(anchor, items) {
  const m = $("ctxmenu");
  closeMenu();
  m.innerHTML = items.map((it, i) => {
    if (it.sep) return `<div class="menu-sep"></div>`;
    if (it.heading) return `<div class="menu-label">${escapeHtml(it.label)}</div>`;
    return `<button type="button" role="menuitem" data-i="${i}"${it.danger ? ' class="danger"' : ""}>` +
           `${it.icon ? icon(it.icon) : ""}<span>${escapeHtml(it.label)}</span></button>`;
  }).join("");
  m.hidden = false;
  const r = anchor.getBoundingClientRect();
  const mw = m.offsetWidth, mh = m.offsetHeight;
  let left = Math.min(r.right - mw, window.innerWidth - mw - 8);
  let top = r.bottom + 6;
  if (top + mh > window.innerHeight - 8) top = r.top - mh - 6;
  m.style.left = Math.max(8, left) + "px";
  m.style.top = Math.max(8, top) + "px";
  m.querySelectorAll("button[data-i]").forEach((btn) => {
    btn.onclick = () => {
      const it = items[Number(btn.dataset.i)];
      closeMenu();
      it.onClick && it.onClick();
    };
  });
  setTimeout(() => document.addEventListener("click", closeMenu, { once: true }), 0);
  m.querySelector("button")?.focus();
}
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeMenu(); });

/* ---------------- theme ---------------- */
function applyTheme(pref) {
  if (pref === "light" || pref === "dark") document.documentElement.dataset.theme = pref;
  else delete document.documentElement.dataset.theme;
  try { localStorage.setItem("ankacloud.theme", pref); } catch {}
  document.querySelectorAll("[data-theme-choice]").forEach((b) => {
    b.classList.toggle("active", b.dataset.themeChoice === pref);
  });
  const note = document.querySelector("[data-theme-note]");
  if (note) note.textContent = pref === "system" ? "Following your system setting." : `Always ${pref}.`;
}
function currentThemePref() {
  try { return localStorage.getItem("ankacloud.theme") || "system"; } catch { return "system"; }
}

/* ---------------- router ---------------- */
const SETTINGS_SECTIONS = [
  { id: "general", label: "General", icon: "settings" },
  { id: "sandbox", label: "Sandbox", icon: "box" },
  { id: "projects", label: "Projects", icon: "repo" },
  { id: "providers", label: "Model providers", icon: "cube" },
  { id: "skills", label: "Skills", icon: "skills" },
  { id: "mcp", label: "MCP servers", icon: "plug" },
  { id: "telegram", label: "Telegram", icon: "send" },
  { id: "notifications", label: "Notifications", icon: "bell" },
  { id: "memory", label: "Memory & persona", icon: "brain" },
  { id: "github", label: "GitHub", icon: "github" },
  { id: "security", label: "Security", icon: "key" },
];

function parseRoute() {
  const h = location.hash || "";
  if (h.startsWith("#github=")) {
    const ok = h === "#github=ok";
    toast(ok ? "GitHub connected" : "GitHub connection failed — see control-plane logs", ok ? "" : "error");
    history.replaceState(null, "", location.pathname + location.search + "#/settings/github");
    return { name: "settings", section: "github" };
  }
  const s = h.match(/^#\/settings(?:\/([a-z-]+))?/);
  if (s) return { name: "settings", section: s[1] && SETTINGS_SECTIONS.some((x) => x.id === s[1]) ? s[1] : "general" };
  if (h.startsWith("#/board")) return { name: "board" };
  const t = h.match(/^#\/threads\/([A-Za-z0-9-]+)/);
  if (t) return { name: "threads", id: t[1] };
  return { name: "threads", id: null };
}

async function route() {
  const next = parseRoute();
  const prev = state.route;
  state.route = next;
  closeMenu();
  document.body.classList.remove("drawer-open");

  if (next.name === "settings") {
    if (state.es) { state.es.close(); state.es = null; }
    syncDrawerInert();
    $("view-thread").hidden = true;
    $("view-board").hidden = true;
    $("view-settings").hidden = false;
    $("settings-link").classList.add("active");
    renderSettingsNav(next.section);
    await openSettingsSection(next.section);
    renderSidebarActive();
    return;
  }

  if (next.name === "board") {
    if (state.es) { state.es.close(); state.es = null; }
    syncDrawerInert();
    $("view-thread").hidden = true;
    $("view-settings").hidden = true;
    $("view-board").hidden = false;
    // Cards carry project names; a direct load of #/board has none yet.
    if (!state.projects.length) await loadProjects();
    renderSidebarActive();
    await refreshBoard();
    return;
  }

  $("settings-link").classList.remove("active");
  if (next.id && (next.id !== prev.id || prev.name !== "threads")) {
    await selectThread(next.id);
  } else if (!next.id) {
    showWelcome();
  } else {
    // Same thread, but coming back from Settings: the views have to swap
    // even though there is nothing to load.
    showThreadView();
  }
}

/* Which of the two top-level views is on screen. route() swaps on every
   navigation, before any await, so picking a thread never leaves Settings on
   screen while the history loads. */
function showThreadView() {
  syncDrawerInert();
  $("view-settings").hidden = true;
  $("view-board").hidden = true;
  $("view-thread").hidden = false;
}

window.addEventListener("hashchange", route);

function go(hash) {
  if (location.hash === hash) route();
  else location.hash = hash;
}

/* ---------------- boot ---------------- */
function boot() {
  dialogHome = [...$("modal-overlay").children];
  bindChrome();
  applyTheme(currentThemePref());
  renderSettingsNav(state.route.section);
  route();
  refreshThreads();
  // The Board link shows a badge even from the sidebar, so load it up front.
  refreshBoard();
  refreshGithubStatus();
  // The sidebar and the board are both derived views of the same threads, so
  // one timer keeps whichever of them is on screen current.
  setInterval(() => {
    if (state.route.name === "threads") refreshThreads();
    else if (state.route.name === "board") refreshBoard();
  }, 30000);
  api("/api/health").then((h) => { if (h && h.version) $("appver").textContent = "v" + h.version; }).catch(() => {});
  document.addEventListener("keydown", onGlobalKey);
  $("msgs").addEventListener("click", (ev) => {
    const a = ev.target.closest && ev.target.closest("a[href]");
    if (!a || !isExternalHref(a.getAttribute("href"))) return;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
  });
}

function onGlobalKey(e) {
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || "") ||
                 document.activeElement?.isContentEditable;
  if (e.key === "Escape") document.body.classList.remove("drawer-open");
  if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
  // An open dialog owns the keyboard: N would replace it with New thread.
  if (!$("modal-overlay").hidden) return;
  if (e.key === "n" || e.key === "N") { e.preventDefault(); newThreadFlow(); }
  if (e.key === "/") { e.preventDefault(); $("thread-search").focus(); }
}

/* The control plane rejected our credentials. Rather than a bar pinned over
   every view (it covered the thread header and pushed the layout down), say
   so once and point at Settings -> Security, which already owns the token. */
function promptForToken() {
  if (state.tokenPrompted) return;
  state.tokenPrompted = true;
  const notice = h("div", { class: "notice notice-warn token-notice", html:
    `${icon("key")}<div><strong>The control plane rejected this browser.</strong> ` +
    `Its Web API token is missing or no longer valid — ` +
    `<a href="#/settings/security">enter it in Settings → Security</a>.</div>` });
  const main = $("main");
  main.insertBefore(notice, main.firstChild);
}

/* The drawer is off-canvas but still focusable on phones; `inert` keeps the
   hidden nav out of the tab order and of assistive tech. Every view swap goes
   through this, so switching to Settings or the board cannot make the closed
   drawer focusable again. */
function syncDrawerInert() {
  $("sidebar").inert = matchMedia("(max-width: 900px)").matches &&
    !document.body.classList.contains("drawer-open");
}

/* chrome that exists once: drawer, search, shortcuts, external links */
function bindChrome() {
  const setDrawer = (open) => {
    document.body.classList.toggle("drawer-open", open);
    syncDrawerInert();
  };
  const openDrawer = () => setDrawer(true);
  const closeDrawer = () => setDrawer(false);
  window.__setDrawer = setDrawer;
  syncDrawerInert();
  matchMedia("(max-width: 900px)").addEventListener("change", syncDrawerInert);
  $("nav-toggle").onclick = openDrawer;
  $("nav-toggle-2").onclick = openDrawer;
  $("nav-toggle-3").onclick = openDrawer;
  $("board-refresh").onclick = () => refreshBoard();
  $("board-link").onclick = closeDrawer;
  $("drawer-close").onclick = closeDrawer;
  $("backdrop").onclick = closeDrawer;
  $("newthread").onclick = newThreadFlow;

  const search = $("thread-search");
  search.addEventListener("input", () => {
    state.query = search.value.trim().toLowerCase();
    renderSidebar();
  });
  search.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { search.value = ""; state.query = ""; renderSidebar(); search.blur(); }
  });
}

/* element factory used by the views */
function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  const rest = { ...(props || {}) };
  const html = typeof rest.html === "string" ? rest.html : null;
  delete rest.html;
  for (const [k, v] of Object.entries(rest)) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (k === "hidden") el.hidden = !!v;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    // A boolean property (checked, disabled, …) must be assigned, not set as an
    // attribute: setAttribute("checked", true) makes the checkbox lie.
    else if (typeof v === "boolean" && typeof el[k] === "boolean") el[k] = v;
    else el.setAttribute(k, v);
  }
  if (html !== null) el.innerHTML = html;
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    el.appendChild(typeof c === "string" || typeof c === "number" ? document.createTextNode(String(c)) : c);
  }
  return el;
}

/* ==========================================================================
   Sidebar: Anka (the home session), then one collapsible group per project,
   then "No project". Archived threads are folded into an "Archived" group at
   the bottom.

   A thread belongs to a project, and the list has to say so at a glance: each
   group header carries the project's color, and every row repeats that color
   as a rail plus, in the flat view, the project's name.
   ========================================================================== */

function threadStatus(t) {
  if (t.agent_state === "running") return { key: "running", label: "Running" };
  if (t.agent_state === "error") return { key: "error", label: "Error" };
  if (t.sandbox_state === "paused") return { key: "paused", label: "Paused" };
  return { key: "idle", label: "Idle" };
}

async function refreshThreads() {
  try {
    const params = new URLSearchParams({ limit: state.loaded, offset: 0 });
    if (state.showArchived) params.set("include_archived", "true");
    const [data, home] = await Promise.all([
      api(`/api/threads?${params}`),
      api(`/api/threads/${HOME_ID}`).catch(() => null),
    ]);
    state.threads = data.threads;
    state.home = home;
    state.hasMore = data.has_more;
    state.total = data.total;
    // Keep the sidebar's project names in sync when a thread is created for a
    // project we have not loaded yet.
    if (!state.projects.length) await loadProjects();
    renderSidebar();
    updateComposer();
  } catch { /* sidebar refresh is best-effort */ }
}

function saveCollapsed() {
  try { localStorage.setItem("ankacloud.collapsed", JSON.stringify([...state.collapsed])); } catch {}
}

function renderSidebar() {
  const nav = $("threadlist");
  nav.innerHTML = "";
  const q = state.query;
  const matches = (t) => !q || (t.title || "").toLowerCase().includes(q) ||
                         (t.project_name || "").toLowerCase().includes(q);

  // Anka sits above the groups, always visible.
  if (state.home) nav.appendChild(renderHomeRow(state.home));

  const active = state.threads.filter((t) => !t.archived_at && matches(t));
  const archived = state.threads.filter((t) => t.archived_at && matches(t));

  renderSideViewToggle();
  if (state.sideView === "flat") {
    // No headers to add a thread from, so the flat list carries its own.
    nav.appendChild(renderNewThreadRow());
  }

  // While searching, the list holds only matches: a "New thread" button would
  // read as a result, and an empty list is the answer, not an empty workspace.
  if (q && !active.length && !archived.length) {
    nav.appendChild(h("div", { class: "side-empty", html: `No threads match <b>${escapeHtml(q)}</b>.` }));
  } else if (!active.length && !archived.length) {
    nav.appendChild(h("div", { class: "side-empty", html: "No threads yet.<br>Start one with <b>New thread</b>." }));
  }

  if (state.sideView === "flat") {
    // One list, newest first (the API's order), each row naming its project.
    for (const t of active) nav.appendChild(renderThreadRow(t, { showProject: true }));
  } else {
    // Group by project, ordered by the project list so groups keep a stable
    // order; unknown projects and "no project" fall through to their own group.
    const byProject = new Map();
    for (const t of active) {
      const key = t.project_id || "";
      if (!byProject.has(key)) byProject.set(key, []);
      byProject.get(key).push(t);
    }
    const order = state.projects.map((p) => p.id).filter((id) => byProject.has(id));
    for (const id of byProject.keys()) if (!order.includes(id)) order.push(id);

    for (const id of order) {
      const list = byProject.get(id);
      const project = state.projects.find((p) => p.id === id) || null;
      nav.appendChild(renderGroup({
        key: id || "none",
        name: project ? project.name : "No project",
        project,
        count: list.length,
        threads: list,
      }));
    }
    if (!q) nav.appendChild(renderNewThreadRow());
  }

  if (archived.length || state.showArchived) {
    nav.appendChild(renderGroup({
      key: "archived", name: "Archived", project: null, count: archived.length, threads: archived,
      archivedGroup: true, showProject: state.sideView === "flat",
    }));
  }

  // "Load more" counts every thread the page has not fetched, archived ones
  // included, so while searching it promises matches the filter would drop.
  if (state.hasMore && !q) {
    const b = h("button", { class: "load-more", type: "button" }, `Load more (${state.total - state.loaded} more)`);
    b.onclick = () => { state.loaded += PAGE_SIZE; refreshThreads(); };
    nav.appendChild(b);
  }
}

function newThread() {
  return h("button", { class: "btn btn-ghost", type: "button", html: `${icon("plus")}<span>New thread</span>` });
}

/* The in-list "New thread": the flat view has no project headers to add a
   thread from, and the grouped view ends with the same button. */
function renderNewThreadRow() {
  const n = newThread();
  n.classList.add("side-new");
  n.onclick = () => newThreadFlow();
  return n;
}

/* Grouped ⇄ flat: the two ways to answer "which project is this thread in?" —
   a header over its threads, or the project's name on every row. */
function renderSideViewToggle() {
  const seg = $("side-view");
  seg.replaceChildren();
  for (const [id, label, title] of [
    ["grouped", "list", "Grouped: threads listed under their project"],
    ["flat", "menu", "Flat: one list, newest first, with the project on every thread"],
  ]) {
    const b = h("button", {
      type: "button", title, "aria-label": title, "aria-pressed": String(state.sideView === id),
      class: state.sideView === id ? "active" : "", html: icon(label),
    });
    b.onclick = () => setSideView(id);
    seg.appendChild(b);
  }
}

function setSideView(view) {
  if (state.sideView === view) return;
  state.sideView = view;
  try { localStorage.setItem("ankacloud.sideView", view); } catch {}
  renderSidebar();
}

function projectColor(t) {
  if (t.project_color) return t.project_color;
  if (t.project_id) return (state.projects.find((p) => p.id === t.project_id) || {}).color || "";
  return "";
}

function renderHomeRow(home) {
  const row = h("div", {
    class: "thread-item home" + (state.route.name === "threads" && state.currentId === HOME_ID ? " active" : ""),
    role: "link", tabindex: "0", dataset: { id: HOME_ID },
  });
  const status = threadStatus(home);
  row.innerHTML =
    `<div class="ti-row"><span class="home-ico">${icon("home")}</span>` +
    `<span class="ti-title">${HOME_NAME}</span></div>` +
    `<div class="ti-meta"><span class="status-dot ${status.key}"></span><span>no sandbox · always on</span></div>`;
  const goHome = () => selectThread(HOME_ID);
  row.onclick = goHome;
  row.onkeydown = (e) => { if (e.key === "Enter") goHome(); };
  return row;
}

function renderGroup({ key, name, project, count, threads, archivedGroup, showProject }) {
  const collapsed = state.collapsed.has(key);
  const color = (project && project.color) || "";
  const group = h("div", { class: "side-group" + (collapsed ? " collapsed" : ""), dataset: { group: key } });
  if (color) group.style.setProperty("--project-color", color);
  const head = h("button", {
    class: "side-group-head", type: "button", "aria-expanded": String(!collapsed),
    title: project ? project.repo_url : name,
  });
  head.innerHTML = `${icon("caret", "caret")}` +
                   (archivedGroup
                     ? `<span class="g-dot" aria-hidden="true">${icon("archive")}</span>`
                     : `<span class="g-dot${color ? "" : " neutral"}" aria-hidden="true"></span>`) +
                   `<span class="g-name">${escapeHtml(name)}</span><span class="g-count">${count}</span>`;
  // A button of its own, beside the toggle button rather than inside it: a
  // nested button is invalid and the outer one would swallow its clicks.
  const row = h("div", { class: "side-group-row" }, head);
  if (project) {
    const add = h("button", {
      class: "g-add", type: "button",
      "aria-label": `New thread in ${project.name}`, title: `New thread in ${project.name}`,
      html: icon("plus"),
    });
    add.onclick = () => newThreadFlow(project.id);
    row.appendChild(add);
  } else {
    // "No project" and "Archived" cannot take a thread: keep the empty column
    // so their count lines up with the projects'.
    row.classList.add("no-add");
  }
  head.onclick = () => {
    if (state.collapsed.has(key)) state.collapsed.delete(key); else state.collapsed.add(key);
    saveCollapsed();
    renderSidebar();
  };
  group.appendChild(row);

  const list = h("div", { class: "side-group-list" });
  if (!collapsed) {
    if (!threads.length) {
      list.appendChild(h("div", { class: "side-empty", style: "padding:8px 10px 10px;text-align:left", html: archivedGroup ? "Nothing archived." : "No threads yet." }));
    }
    for (const t of threads) list.appendChild(renderThreadRow(t, { showProject }));
  }
  group.appendChild(list);
  return group;
}

function renderThreadRow(t, { showProject = false } = {}) {
  const isActive = state.route.name === "threads" && state.currentId === t.id;
  const status = threadStatus(t);
  const color = projectColor(t);
  const row = h("div", {
    class: "thread-item" + (isActive ? " active" : "") + (t.archived_at ? " archived" : "") + (color ? " tinted" : ""),
    role: "link", tabindex: "0", dataset: { id: t.id }, title: t.title,
  });
  if (color) row.style.setProperty("--project-color", color);
  const busy = t.agent_state === "running";
  row.innerHTML =
    `<div class="ti-row"><span class="status-dot ${status.key}"></span>` +
    `<span class="ti-title">${escapeHtml(t.title || "Untitled")}</span>` +
    `<button class="icon-btn ti-more" type="button" aria-label="Thread actions">${icon("more")}</button></div>` +
    (showProject
      ? `<div class="ti-project"><span class="p-dot" aria-hidden="true"></span>` +
        `<span class="p-name">${escapeHtml(t.project_name || "No project")}</span></div>`
      : "") +
    `<div class="ti-meta">` +
    (busy ? `<span class="ti-busy"><span class="dot"></span>Working</span><span class="sep">·</span>` : "") +
    (status.key === "paused" ? `<span>Paused</span><span class="sep">·</span>` : "") +
    (status.key === "error" ? `<span style="color:var(--danger)">Error</span><span class="sep">·</span>` : "") +
    (t.archived_at ? `<span>Archived</span><span class="sep">·</span>` : "") +
    `<span class="ti-time">${relTime(t.last_active_at)}</span></div>`;
  const open = () => selectThread(t.id);
  row.onclick = open;
  row.onkeydown = (e) => { if (e.key === "Enter") open(); };
  row.querySelector(".ti-more").onclick = (e) => {
    e.stopPropagation();
    openThreadMenu(t, e.currentTarget);
  };
  return row;
}

/* A one-glance count in the sidebar's Board link: everything still moving or
   waiting on the user. */
function renderBoardBadge() {
  const open = (state.board || []).filter((t) => boardBucket(t) !== "done").length;
  const el = $("board-count");
  el.textContent = open ? String(open) : "";
  el.hidden = !open;
}

function renderSidebarActive() {
  // Cheap highlight update without re-rendering the whole list.
  for (const el of $("threadlist").querySelectorAll(".thread-item")) {
    el.classList.toggle("active", state.route.name === "threads" && el.dataset.id === state.currentId);
  }
  $("settings-link").classList.toggle("active", state.route.name === "settings");
  $("board-link").classList.toggle("active", state.route.name === "board");
}

function openThreadMenu(t, anchor) {
  const items = [
    { label: "Rename", icon: "pencil", onClick: () => renameThread(t) },
    { label: "Skills…", icon: "skills", onClick: () => openThreadSkills(t) },
    { label: "MCP servers…", icon: "plug", onClick: () => openThreadMcp(t) },
    { label: "Copy link", icon: "external", onClick: () => copyThreadLink(t.id) },
  ];
  if (!t.archived_at) {
    items.push({ sep: true });
    items.push({ label: "Archive thread", icon: "archive", danger: true, onClick: () => archiveThread(t.id) });
  }
  openMenu(anchor, items);
}

async function copyThreadLink(id) {
  const url = `${location.origin}${location.pathname}#/threads/${id}`;
  toast(await copyText(url) ? "Link copied" : "Could not copy");
}

async function renameThread(t) {
  const next = (await showModal({ title: "Rename thread", input: t.title || "", okText: "Save" }))?.trim();
  if (!next || next === t.title) return;
  try {
    await api(`/api/threads/${t.id}/rename`, { method: "POST", body: JSON.stringify({ title: next }) });
    t.title = next;
    if (state.currentId === t.id) {
      state.currentTitle = next;
      if (state.currentThread) state.currentThread.title = next;
      renderThreadHeader(state.currentThread || t);
    }
    refreshThreads();
  } catch (e) { toast(e.message, "error"); }
}

async function archiveThread(id) {
  const ok = await showModal({
    title: "Archive thread",
    body: "The sandbox is destroyed and the thread is archived. Its history stays readable under Archived.",
    okText: "Archive", okClass: "danger",
  });
  if (!ok) return;
  try {
    await api(`/api/threads/${id}/archive`, { method: "POST", body: "{}" });
    markThreadArchived(id);
    refreshThreads();
  } catch (e) { toast(e.message, "error"); }
}

/* Reflect an archive in the objects the open view reads. The server sets
   archived_at, but the thread's menu and the composer read state.currentThread
   and the sidebar rows, and refreshThreads() only re-fetches the list — so
   without this the open thread keeps offering "Archive thread" for a thread
   that is already gone (a second click re-runs the archive). */
function markThreadArchived(id) {
  const archivedAt = Date.now() / 1000;
  for (const t of [state.currentThread, ...state.threads]) {
    if (t && t.id === id && !t.archived_at) t.archived_at = archivedAt;
  }
  if (state.currentId === id && state.currentThread) renderThreadHeader(state.currentThread);
  updateComposer();
}

/* New thread: pick a project, model and effort (and optionally skills) before
   creating. Model / effort default to the resolved provider's (project default
   -> global default -> env); the fields only carry a per-thread override. */
async function newThreadFlow(presetProjectId) {
  try {
    const [projects, available, notifications, providers] = await Promise.all([
      loadProjects(), loadSkills(),
      api("/api/settings/notifications").catch(() => ({ enabled: false })),
      loadProviders(),
    ]);
    const def = providers.find((p) => p.is_default) || null;
    // A thread picks a provider row per enabled model: the model name, its
    // context window / output limit and effort all travel as configured, so
    // custom model names are never sized by the sandbox's heuristics.
    const models = providers.flatMap((p) => (p.models || []).map((m) => ({ p, m })));
    const modelSel = h("select", { class: "input input-select" },
      h("option", { value: "", text: `Default — ${def && def.models?.length ? `${def.name} · ${def.models.find((m) => m.is_default)?.model}` : "project / global provider"}` }),
      ...models.filter(({ m }) => !(def && def.id === m.provider_id && m.is_default))
        .map(({ p, m }) => h("option", { value: m.id, text: `${p.name} · ${m.model}` })));
    const projectSel = h("select", { class: "input input-select" },
      h("option", { value: "", text: "No project" }),
      ...projects.map((p) => h("option", { value: p.id, text: p.name })));
    // A project's "+" already names the project: preselect it.
    if (projects.some((p) => p.id === presetProjectId)) projectSel.value = presetProjectId;
    const effortSel = h("select", { class: "input input-select" },
      h("option", { value: "", text: "Provider setting" }),
      ...["minimal", "low", "medium", "high", "xhigh", "max", "none"]
        .map((e) => h("option", { value: e, text: e })));
    const body = h("div", { class: "modal-fields" },
      h("p", { class: "help", text: projects.length
        ? "Pick the project this thread works in: the agent gets the repo, its env and its default model."
        : "No projects yet — the thread starts without a repo. Add projects in Settings → Projects." }),
      projects.length
        ? h("div", { class: "field" },
            h("span", { class: "field-label", text: "Project" }), projectSel)
        : null,
      h("div", { class: "field" },
        h("span", { class: "field-label", text: "Model" }), modelSel,
        h("span", { class: "help", text: "Provider, model and its context window / output limits travel as configured." })),
      h("div", { class: "field" },
        h("span", { class: "field-label", text: "Reasoning effort" }), effortSel,
        h("span", { class: "help", text: "Higher effort reasons more carefully, and more slowly." })),
    );
    // The picker is a choice only when a thread cannot mount the whole
    // catalog: at or below the limit an unbound thread already mounts every
    // skill, so a tick list would offer a decision that is already the default.
    // A skill whose SKILL.md does not parse is not a skill here either: the
    // rule counts usable names only and the API refuses to bind the rest, so
    // it is neither offered nor counted.
    const bm = state.bindingMode;
    const usable = available.filter((sk) => !sk.error);
    const offerSkills = !!bm && !bm.default_bind && usable.length > 0;
    const picked = await showModal({
      title: "New thread",
      body,
      extra: offerSkills
        ? { label: `Skills — tick the ones this thread may use (${usable.length} on the control plane, limit ${bm.default_bind_max})`,
            options: usable.map((sk) => ({ value: sk.name, label: sk.name, desc: sk.description || "" })) }
        : undefined,
      // Configured or not, the choice is offered: without a notify bot the API
      // refuses it and the toast says where to set one up.
      options: [{
        value: "notify", label: "Notify me on Telegram when a turn finishes",
        desc: notifications.enabled ? "" : "Not configured yet — Settings → Notifications",
      }],
      okText: "Create",
    });
    if (picked === null) return;
    // Above the limit an empty tick list is a real answer: this thread mounts
    // no skill. It never falls back to the first N.
    const skills = offerSkills
      ? [...$("modal-extra").querySelectorAll("input[type=checkbox]")].filter((el) => el.checked && el.value !== "notify").map((el) => el.value)
      : [];
    const notify = !!$("modal-extra").querySelector('input[value="notify"]:checked');
    const t = await api("/api/threads", {
      method: "POST",
      body: JSON.stringify({ title: "New thread", project_id: projectSel.value || undefined,
                             skills, notify_on_complete: notify,
                             model_id: modelSel.value || undefined,
                             effort: effortSel.value || undefined }),
    });
    state.loaded = Math.max(state.loaded, PAGE_SIZE);
    await refreshThreads();
    go(`#/threads/${t.id}`);
  } catch (e) { toast(e.message, "error"); }
}

/* ---------------- GitHub connection status ---------------- */
async function refreshGithubStatus() {
  const el = $("gh-status");
  if (!el) return;
  let s;
  try { s = await api("/api/github/status"); }
  catch { el.innerHTML = ""; return; }
  state.github = s;
  if (s.mode === "user" && s.authorized) {
    el.innerHTML = `<span class="status-dot ok"></span><span>GitHub · ${escapeHtml(s.login || "connected")}</span>`;
  } else if (s.mode === "user") {
    const href = "/auth/github/start" + (token ? "?t=" + encodeURIComponent(token) : "");
    el.innerHTML = `<span class="status-dot warn"></span><span>GitHub not connected</span>` +
                   `<a href="${escapeHtml(href)}">Connect</a>`;
  } else if (s.mode === "pat") {
    el.innerHTML = `<span class="status-dot ok"></span><span>GitHub · PAT${s.login ? " (" + escapeHtml(s.login) + ")" : ""}</span>`;
  } else {
    el.innerHTML = "";
  }
}

/* ==========================================================================
   Board: every thread as a card in the column of its progress. The column
   comes from the server (/api/board), which derives it from the thread's
   last turn; this surface only draws it.
   ========================================================================== */

// Lanes run in the order work moves through them. `needs_you` (the agent
// stopped with an error) sits next to "Todo" so an attention-needed lane is
// never at the far end of a horizontal scroll.
const BOARD_COLUMNS = [
  { id: "todo", label: "Todo", hint: "Created, no message yet" },
  { id: "progress", label: "In progress", hint: "The agent is working" },
  { id: "needs_you", label: "Needs you", hint: "The last turn failed" },
  { id: "waiting", label: "Waiting for you", hint: "Answered — reply to continue" },
  { id: "done", label: "Done", hint: "Finished" },
];
const BOARD_SWIPE_PX = 60;

function boardBucket(t) {
  if (t.column === "needs_you" || t.column === "waiting" || t.column === "progress") return t.column;
  return "done";
}

async function refreshBoard() {
  try {
    const data = await api("/api/board");
    state.board = data.threads || [];
    renderBoard();
  } catch (e) {
    if (state.route.name === "board") toast(`Could not load the board: ${e.message}`, "error");
  }
}

function renderBoard() {
  if (state.route.name !== "board") return;
  const items = state.board || [];
  renderBoardBadge();
  const groups = new Map(BOARD_COLUMNS.map((c) => [c.id, []]));
  for (const t of items) groups.get(boardBucket(t)).push(t);

  const board = $("board");
  board.innerHTML = "";
  for (const col of BOARD_COLUMNS) {
    const list = groups.get(col.id);
    const lane = h("section", { class: `board-col col-${col.id}`, dataset: { column: col.id },
      "aria-label": `${col.label}: ${list.length}` });
    const head = h("header", { class: "board-col-head", title: col.hint });
    head.innerHTML = `<span class="col-dot" aria-hidden="true"></span>` +
      `<span class="col-name">${escapeHtml(col.label)}</span>` +
      `<span class="col-count">${list.length}</span>`;
    lane.appendChild(head);
    const body = h("div", { class: "board-col-body" });
    if (!list.length) {
      body.appendChild(h("div", { class: "board-empty", text: col.hint }));
    } else {
      for (const t of list) body.appendChild(renderBoardCard(t));
    }
    lane.appendChild(body);
    board.appendChild(lane);
  }

  const count = (ids) => items.filter((t) => ids.includes(boardBucket(t))).length;
  const attention = count(["needs_you", "waiting"]);
  $("board-summary").innerHTML =
    `<span class="bs-item"><b>${items.length}</b> thread${items.length === 1 ? "" : "s"}</span>` +
    `<span class="bs-item"><span class="col-dot col-dot-progress" aria-hidden="true"></span>` +
    `<b>${count(["progress"])}</b> working</span>` +
    `<span class="bs-item"><span class="col-dot col-dot-waiting" aria-hidden="true"></span>` +
    `<b>${attention}</b> waiting on you</span>` +
    `<span class="bs-item bs-hint">Tap a card to open the thread</span>`;
  $("board-meta").textContent = items.length ? `Updated ${new Date().toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}` : "";
}

function boardProject(t) {
  return state.projects.find((p) => p.id === t.project_id) || null;
}

function renderBoardCard(t) {
  const project = boardProject(t);
  const home = t.kind === "home";
  const when = t.last_message_at || t.last_active_at;
  const working = t.column === "progress";
  const card = h("a", {
    class: `board-card kind-${boardBucket(t)}` + (home ? " is-home" : ""),
    href: home ? `#/threads/${HOME_ID}` : `#/threads/${t.id}`,
    dataset: { id: t.id, column: t.column },
  });
  card.innerHTML =
    `<div class="bc-top"><span class="bc-status">${escapeHtml(t.status)}</span>` +
    (working ? `<span class="bc-live" aria-hidden="true"><span class="dot"></span></span>` : "") +
    `<span class="bc-when" title="Last activity">${escapeHtml(relTime(when))}</span></div>` +
    `<div class="bc-title">${home ? icon("home") + `<span>${HOME_NAME}</span>` : escapeHtml(t.title)}</div>` +
    `<div class="bc-meta">` +
    `<span class="bc-project">${icon(project ? "repo" : "folder")}${escapeHtml(project ? project.name : "No project")}</span>` +
    (t.branch ? `<span class="bc-branch mono" title="${escapeHtml(t.branch)}">${escapeHtml(t.branch)}</span>` : "") +
    (t.origin === "home" ? `<span class="bc-origin">via ${HOME_NAME}</span>` : "") +
    `</div>`;
  // Phones: a lane is wider than the screen, so a horizontal swipe on a card
  // moves between lanes instead of following the link.
  let start = null;
  card.addEventListener("touchstart", (e) => {
    start = e.touches.length === 1 ? { x: e.touches[0].clientX, y: e.touches[0].clientY } : null;
  }, { passive: true });
  card.addEventListener("touchend", (e) => {
    if (!start) return;
    const dx = e.changedTouches[0].clientX - start.x;
    const dy = e.changedTouches[0].clientY - start.y;
    start = null;
    if (Math.abs(dx) < BOARD_SWIPE_PX || Math.abs(dx) < Math.abs(dy) * 1.5) return;
    e.preventDefault();
    boardScroll(dx < 0 ? 1 : -1);
  });
  return card;
}

/* Move the board one lane (or a page, on a phone) horizontally, without
   scrolling the page itself. */
function boardScroll(direction) {
  const board = $("board");
  const step = direction * (board.clientWidth * 0.8);
  board.scrollBy({ left: step, behavior: "smooth" });
}

/* ==========================================================================
   Thread view
   ========================================================================== */

const RENDERED_TYPES = ["user.message", "user.steered", "assistant.message", "turn.error", "turn.recovering", "turn.cancelled",
  "thread.archived", "thread.titled", "home.reset", "tool", "turn.start", "chunk", "reasoning", "sandbox.setup",
  "thread.skills"];
// History skips "chunk": it is a token fragment, and the assistant.message at
// the end of the turn carries the whole answer. Chunks are live-only on the
// server for the same reason — never stored, so there is nothing to replay.
// "turn.recovering" is live-only too: a transient note the terminal event
// supersedes.
const HISTORY_TYPES = RENDERED_TYPES.filter((t) => t !== "chunk" && t !== "turn.recovering");
const LIVE_TYPES = RENDERED_TYPES.filter((t) => t !== "home.reset");
// A turn is the unit history is windowed by: its user.message starts it.
const TURN_TYPES = ["user.message", "user.steered", "assistant.message", "turn.error", "turn.recovering", "turn.cancelled",
  "thread.archived", "tool", "turn.start", "reasoning", "sandbox.setup", "thread.skills"];
// A live event the history already drew (it arrived while the history was
// loading) must not draw twice; chunks carry no id, so they always draw.
const eventKey = (ev) => ev.type === "chunk" ? null : `${ev.type}:${ev.turn_id || ""}:${ev.seq}`;

function nearBottom(el) { return el.scrollHeight - el.scrollTop - el.clientHeight < 160; }
/* The conversation scrolls smoothly (CSS), and a streamed answer appends a
   chunk every few frames. Asking for a smooth scroll on every chunk restarts
   the animation before it has moved, so the view stays where it was while the
   answer grows below it — on a phone the whole turn ends up off screen. New
   content therefore jumps to the bottom, and only once the stream goes quiet
   does a fresh message ease in. */
function scrollToBottom(force, instant) {
  const el = $("msgs");
  // A page that is not laid out (background tab, hidden view) reports no
  // height to scroll: try again once it is on screen.
  if (!el.clientHeight) return;
  if (!force && !nearBottom(el)) return;
  const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
  if (gap < 4) { state.settledAt = performance.now(); return; }
  if (instant || gap > 400 || performance.now() - state.scrolledAt < 120) {
    const prev = el.style.scrollBehavior;
    el.style.scrollBehavior = "auto";
    el.scrollTop = el.scrollHeight;
    el.style.scrollBehavior = prev || "";
  } else if (performance.now() - state.settledAt > 200) {
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }
  state.scrolledAt = performance.now();
}

function showWelcome() {
  showThreadView();
  clearPendingImages();
  state.currentId = null;
  state.currentThread = null;
  if (state.es) { state.es.close(); state.es = null; }
  $("sb-title").textContent = "Welcome";
  $("tb-crumbs").innerHTML = "";
  $("sb-meta").innerHTML = "";
  $("btn-reset").hidden = true;
  $("thread-menu").hidden = true;
  const msgs = $("msgs");
  msgs.innerHTML = "";
  const empty = h("div", { class: "empty-state" });
  empty.innerHTML = `<div class="glyph"></div><h3>Start something</h3>` +
    `<p>Each thread is an agent in its own cloud sandbox — it can read code, run commands and open pull requests. ` +
    `${HOME_NAME} answers without a sandbox and can dispatch threads for you.</p>` +
    `<div class="suggestions">` +
    `<button data-s="new">New thread</button>` +
    `<button data-s="home">Ask ${HOME_NAME}</button>` +
    `<button data-s="projects">Set up a project</button></div>`;
  empty.querySelector('[data-s="new"]').onclick = () => newThreadFlow();
  empty.querySelector('[data-s="home"]').onclick = () => selectThread(HOME_ID);
  empty.querySelector('[data-s="projects"]').onclick = () => go("#/settings/projects");
  msgs.appendChild(empty);
  setRunning(false);
  updateComposer();
  renderSidebarActive();
}

async function selectThread(id) {
  showThreadView();
  window.__setDrawer?.(false);
  document.activeElement?.blur();
  if (location.hash !== `#/threads/${id}`) history.replaceState(null, "", `#/threads/${id}`);
  if (state.route.name !== "threads") state.route = { name: "threads", id };

  state.route.id = id;
  clearPendingImages();
  state.currentId = id; state.currentTitle = ""; state.lastSeq = 0; state.rendered = new Set();
  state.turn = null; state.running = false; state.toolGroup = null; state.lastBubble = null;
  renderSidebarActive();
  if (state.es) { state.es.close(); state.es = null; }

  const msgs = $("msgs");
  msgs.innerHTML = `<div class="empty-state"><p>Loading…</p></div>`;
  let t;
  try {
    t = await api("/api/threads/" + id);
  } catch (e) {
    if (state.currentId !== id) return;
    msgs.innerHTML = "";
    msgs.appendChild(h("div", { class: "empty-state", html: `<h3>Thread not found</h3><p>${escapeHtml(e.message)}</p>` }));
    return;
  }
  // The header names the session and its actions (Home alone has "New
  // session"), so a slower response for a thread the user already left must
  // not repaint it over the one on screen.
  if (state.currentId !== id) return;
  state.currentTitle = t.title;
  state.currentThread = t;
  renderThreadHeader(t);

  // Every event is one SQLite row and every streamed chunk is an event, so a
  // long thread is mostly chunks. Chunks only exist to stream an answer that
  // assistant.message then states in full, so history asks for the rendered
  // types only: a 60-turn thread is a few hundred KB instead of several MB
  // over the phone. The live stream still carries chunks for the turn in
  // flight. Paging continues until a short page: the API caps a page at
  // `limit` events, and the client cannot tell "the store ran out" from "the
  // page was full".
  const data = { events: [] };
  let after = 0;
  for (;;) {
    let page;
    try {
      page = await api(`/api/threads/${id}/events?after_seq=${after}&limit=1000&types=${HISTORY_TYPES.join(",")}`);
    } catch (e) {
      // One failed page must not strand the view on "Loading…": show what we
      // have and keep the live stream connected.
      if (!data.events.length) {
        msgs.innerHTML = "";
        msgs.appendChild(h("div", { class: "empty-state", html: `<h3>Could not load history</h3><p>${escapeHtml(e.message)}</p>` }));
        return;
      }
      toast(`History incomplete: ${e.message}`, "error");
      break;
    }
    const pageEvents = page.events || [];
    data.events = data.events.concat(pageEvents);
    if (pageEvents.length < 1000) break;
    after = pageEvents[pageEvents.length - 1].seq;
  }
  if (state.currentId !== id) return;  // user switched while loading

  msgs.innerHTML = "";
  // A home.reset event starts a fresh session: replay from the last one.
  let from = 0;
  for (let i = data.events.length - 1; i >= 0; i--) {
    if (data.events[i].type === "home.reset") { from = i; break; }
  }
  const shown = data.events.slice(from).filter((ev) => TURN_TYPES.includes(ev.type));
  // Rendering the whole thread at once blocks the main thread on a phone;
  // show a window of recent turns and let "Show earlier" prepend the rest.
  const starts = shown.flatMap((ev, i) => ev.type === "user.message" ? [i] : []);
  const start = starts.length > HISTORY_TURNS ? starts[starts.length - HISTORY_TURNS] : 0;
  state.rendered = new Set(shown.slice(start).map(eventKey).filter(Boolean));
  for (const ev of shown.slice(start)) applyEvent(ev, { replay: true });
  if (!shown.length) renderThreadEmpty(t);
  if (start > 0) {
    const earlier = h("button", { class: "btn btn-ghost btn-sm load-earlier", type: "button",
      text: `Show ${starts.length - HISTORY_TURNS} earlier messages` });
    earlier.onclick = () => {
      earlier.remove();
      // Earlier events are older than everything applied so far, and replay
      // skips events at or below lastSeq, so the window has to start over.
      // The button is gone by now; earlier turns go above the first one.
      const seen = state.lastSeq;
      state.lastSeq = 0;
      state.replayBefore = msgs.firstElementChild;
      try { for (const ev of shown.slice(0, start)) applyEvent(ev, { replay: true }); }
      finally { state.lastSeq = seen; state.replayBefore = null; }
      // Keep the reader where they were: scroll by the height added above.
      if (anchor) msgs.scrollTop += anchor.offsetTop - before;
    };
    msgs.prepend(earlier);
  }
  scrollToBottom(true, true);
  const row = id === HOME_ID ? state.home : state.threads.find((x) => x.id === id);
  setRunning((t.agent_state || (row && row.agent_state)) === "running");

  // The stream replays its own backlog from after_seq, so it must not repeat
  // history: start after the last event loaded. Only a full final page leaves
  // the last events unloaded — then ask from the highest seq there is.
  const last = data.events[data.events.length - 1];
  const more = data.events.length > 0 && data.events.length % 1000 === 0;
  const streamFrom = last ? (more ? Number.MAX_SAFE_INTEGER : last.seq) : 0;
  // EventSource cannot set an Authorization header, so the token rides in the
  // query string (web_auth accepts ?t= on every guarded path, the same escape
  // hatch portal links use).
  const auth = token ? `&t=${encodeURIComponent(token)}` : "";
  state.es = new EventSource(`/api/threads/${id}/stream?after_seq=${streamFrom}&types=${LIVE_TYPES.join(",")}${auth}`);
  state.es.onmessage = (m) => {
    if (state.currentId !== id) return;
    let ev;
    try { ev = JSON.parse(m.data); } catch { return; }
    const key = eventKey(ev);
    if (key && state.rendered.delete(key)) return;
    applyEvent(ev);
  };
  refreshThreads();
}

function renderThreadEmpty(t) {
  const home = t.id === HOME_ID;
  const empty = h("div", { class: "empty-state" });
  empty.innerHTML = `<div class="glyph"></div>` +
    (home
      ? `<p>Ask anything that does not need a sandbox: memory, what ran where, or dispatch a thread to do the work.</p>` +
        `<div class="suggestions"><button data-s="1">What did I work on yesterday?</button><button data-s="2">Start a thread for the ankacloud repo</button></div>`
      : `<h3>Ready when you are</h3><p>Describe the task. The agent works inside its own sandbox and reports back here.</p>` +
        `<div class="suggestions"><button data-s="1">Summarize this repository</button><button data-s="2">Run the tests and fix failures</button></div>`);
  empty.querySelectorAll("[data-s]").forEach((b) => {
    b.onclick = () => { $("input").value = b.textContent; autosize(); $("input").focus(); };
  });
  $("msgs").appendChild(empty);
}

function renderThreadHeader(t) {
  const home = t.id === HOME_ID;
  $("sb-title").textContent = t.title || "Untitled";
  document.title = `${t.title || "ankacloud"} · ankacloud`;
  const crumbs = $("tb-crumbs");
  const project = state.projects.find((p) => p.id === t.project_id);
  crumbs.innerHTML = project
    ? `<a href="#/settings/projects">${escapeHtml(project.name)}</a><span class="crumb-sep">/</span><span>${escapeHtml(t.branch || project.default_branch || "main")}</span>`
    : `<span>${home ? HOME_NAME : "No project"}</span>`;
  const status = threadStatus(t);
  const meta = $("sb-meta");
  if (home) {
    meta.innerHTML = `<span class="status-dot ${status.key}"></span><span>${escapeHtml(status.label)}</span>`;
  } else {
    meta.innerHTML = `<span class="status-dot ${status.key}"></span><span>${escapeHtml(status.label)}</span>` +
      (t.llm_provider_name ? `<span class="crumb-sep">·</span><span title="model">${escapeHtml(t.llm_model ? `${t.llm_provider_name} · ${t.llm_model}` : t.llm_provider_name)}</span>` : "") +
      (t.sandbox_provider_name ? `<span class="crumb-sep">·</span><span title="sandbox provider">${escapeHtml(t.sandbox_provider_name)}</span>` : "") +
      (t.sandbox_id ? `<span class="crumb-sep">·</span><span class="mono" title="${escapeHtml(t.sandbox_id)}">${escapeHtml(String(t.sandbox_id).slice(0, 12))}</span>` : "");
  }
  $("btn-reset").hidden = !home;
  $("thread-menu").hidden = false;
  // The port shortcut lives in the thread menu; the header keeps only actions.
  $("portal-port").value = "";
  // Phones have no room for two labelled buttons next to the title.
  $("btn-reset").classList.add("btn-icon-only");
  updateComposer();
}

function setRunning(running) {
  state.running = running;
  if (!running) {
    const t = $("thinking"); if (t) t.remove();
    // The turn is over: follow its last frames. Only the user's own scroll
    // stops the view from following while the agent is still working.
    scrollToBottom(true);
  }
  updateComposer();
}

/* The header's status pill is part of the cached thread object; a turn
   changes agent_state without reloading the page, so keep the header (and
   the sidebar row) in step with the live events. */
function setThreadAgentState(agentState) {
  const t = state.currentThread;
  if (!t || state.route.name !== "threads" || state.currentId !== t.id) return;
  if (t.agent_state === agentState) return;
  t.agent_state = agentState;
  renderThreadHeader(t);
  refreshThreads();
}

function updateComposer() {
  const cur = state.currentThread || state.threads.find((x) => x.id === state.currentId);
  const archived = !!(cur && cur.archived_at);
  const hasThread = !!state.currentId && state.route.name === "threads";
  // Both sandbox threads and the in-process Home session accept steers while
  // their turn runs; idle messages start a new turn.
  const canSteer = state.running;
  $("send").disabled = state.sending || (!canSteer && state.running) || !hasThread || archived;
  $("cancel").hidden = !state.running;
  $("input").disabled = !hasThread || archived;
  const hint = $("composer-hint");
  if (!hasThread) hint.textContent = "";
  else if (archived) hint.textContent = "This thread is archived — it is read-only.";
  else if (canSteer) hint.textContent = "Agent is working — your message steers this turn; Stop cancels it.";
  else if (state.running) hint.textContent = "Agent is working — you can stop it, or send after it finishes.";
  else hint.textContent = "Enter for newline · ⌘/Ctrl + Enter to send";
}

/* ---------------- bubbles ---------------- */
function msgText(el) {
  const clone = el.cloneNode(true);
  clone.querySelectorAll(".msg-foot").forEach((f) => f.remove());
  return clone.textContent.trim();
}

/* Speed chip under an answer. A turn has one measured segment per LLM
   response (tool calls split them), so a long turn can produce many: show
   their overall summary. The tooltip only explains how the estimate is
   measured, without a per-response breakdown.
   The token count is an estimate (chars/3, server-side — the sandbox's stream
   carries no usage), hence the "~"; TTFT is first-chunk latency measured by
   the control plane. */
function fmtTTFT(ms) {
  if (ms == null) return "";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.max(1, Math.round(ms))}ms`;
}

function speedChip(seg) {
  const parts = [`~${Math.round(seg.tokens_per_second)} tok/s`];
  if (seg.ttft_ms != null) parts.push(`TTFT ${fmtTTFT(seg.ttft_ms)}`);
  return parts.join(" · ");
}

function speedSummary(speed) {
  if (speed.length === 1) return speedChip(speed[0]);
  // Overall rate: total tokens over total streaming time (TTFT excluded).
  const tokens = speed.reduce((n, s) => n + (Number(s.tokens) || 0), 0);
  const span = speed.reduce((n, s) => {
    const tps = Number(s.tokens_per_second);
    const tok = Number(s.tokens);
    return n + (tps > 0 && Number.isFinite(tok) ? tok / tps : 0);
  }, 0);
  const tps = span > 0 ? tokens / span
    : speed.reduce((n, s) => n + (Number(s.tokens_per_second) || 0), 0) / speed.length;
  const ttfts = speed.map((s) => s.ttft_ms).filter((ms) => ms != null);
  const parts = [`~${Math.round(tps)} tok/s avg`];
  if (ttfts.length) {
    const avg = ttfts.reduce((a, b) => a + b, 0) / ttfts.length;
    parts.push(`TTFT ${fmtTTFT(avg)} avg`);
  }
  parts.push(`${speed.length} responses`);
  return parts.join(" · ");
}

function speedEl(speed) {
  if (!Array.isArray(speed) || !speed.length) return null;
  const el = h("span", { class: "speed" });
  el.textContent = speedSummary(speed);
  el.title = "Estimated from streamed characters (~3 chars/token); TTFT is the "
    + "latency to the first token of each response, measured at the control plane.";
  return el;
}

function footEl({ ts, turnId, text, speed }) {
  const f = h("div", { class: "msg-foot" });
  if (ts) f.appendChild(h("span", { text: relTime(ts) }));
  if (turnId) f.appendChild(h("span", { class: "turn-id", text: turnId }));
  const spd = speedEl(speed);
  if (spd) f.appendChild(spd);
  const btn = h("button", { class: "copy", type: "button", title: "Copy", "aria-label": "Copy message",
                            html: `${icon("copy")}<span>Copy</span>` });
  btn.onclick = async () => {
    const ok = await copyText(text ? text() : msgText(btn.closest(".turn")));
    btn.innerHTML = ok ? `${icon("check")}<span>Copied</span>` : `${icon("alert")}<span>Failed</span>`;
    setTimeout(() => { btn.innerHTML = `${icon("copy")}<span>Copy</span>`; }, 1400);
  };
  f.appendChild(btn);
  return f;
}

/* One turn = user bubble + agent block. The agent block holds reasoning,
   tool calls, setup rows and the streamed answer, in event order. */
function ensureTurn(turnId, replay = false) {
  const msgs = $("msgs");
  msgs.querySelector("#empty")?.remove();
  msgs.querySelector(".empty-state")?.remove();
  let el = msgs.querySelector(`.turn[data-turn="${CSS.escape(String(turnId))}"]`);
  // A turn whose events arrived out of order in history (or in two pages)
  // moves to where it is being replayed.
  if (el && replay && state.replayBefore?.isConnected) state.replayBefore.before(el);
  if (el) return el;
  el = h("div", { class: "turn", dataset: { turn: turnId || "" } });
  el.appendChild(h("div", { class: "agent-block" }));
  // Replaying earlier history inserts above what is already shown.
  const before = state.replayBefore;
  if (before && before.isConnected) before.before(el);
  else msgs.appendChild(el);
  return el;
}

function agentBlock(turnEl) {
  let b = turnEl.querySelector(":scope > .agent-block");
  if (!b) { b = h("div", { class: "agent-block" }); turnEl.appendChild(b); }
  return b;
}

/* Reasoning and tool groups belong above the answer they produced, so they
   are inserted in front of the answer group once it exists. */
function insertBeforeAnswer(turnEl, el) {
  const block = agentBlock(turnEl);
  const answer = block.querySelector(":scope > .answer");
  if (answer) block.insertBefore(el, answer);
  else block.appendChild(el);
  return el;
}

/* Attachments are served behind the web token: <img> cannot set an
   Authorization header, so the token rides in the query string (?t=), the
   same escape hatch the event stream and portal links use. */
function attachmentUrl(id) {
  const auth = token ? "?t=" + encodeURIComponent(token) : "";
  return `/api/attachments/${encodeURIComponent(id)}${auth}`;
}

function addUserBubble(content, ts, turnId, { replay = false, attachments = [] } = {}) {
  const turnEl = ensureTurn(turnId || `u-${ts || Date.now()}`, replay);
  const wrap = h("div", { class: "turn-user" });
  wrap.innerHTML = `<div class="bubble"></div>`;
  const bubble = wrap.firstChild;
  if (content) bubble.textContent = content;
  else if (attachments.length) bubble.classList.add("attachments-only");
  if (attachments.length) {
    const imgs = h("div", { class: "bubble-imgs" });
    for (const att of attachments) {
      const a = h("a", { href: attachmentUrl(att.id), target: "_blank", rel: "noopener",
                         title: att.name || "image" });
      const img = h("img", { class: "attach-img", src: attachmentUrl(att.id),
                             alt: att.name || "attached image", loading: "lazy" });
      a.appendChild(img);
      imgs.appendChild(a);
    }
    bubble.appendChild(imgs);
  }
  wrap.appendChild(footEl({ ts, text: () => content || attachments.map((a) => a.name || "image").join(", ") }));
  turnEl.prepend(wrap);
  // A user message starts a new turn: the following events belong to it.
  state.toolGroup = null;
  scrollToBottom();
}

/* A message accepted while the turn was running: it stays inside the same
   turn, in the place the agent will see it (before the answer it shapes). */
function addSteerBubble(content, ts, turnId) {
  const turnEl = ensureTurn(turnId || (state.turn && state.turn.id) || "steer");
  const wrap = h("div", { class: "turn-steer" });
  wrap.innerHTML = `<span class="steer-tag">Steer</span><div class="bubble"></div>`;
  wrap.querySelector(".bubble").textContent = content;
  wrap.appendChild(footEl({ ts, text: () => content }));
  insertBeforeAnswer(turnEl, wrap);
  state.toolGroup = null;
  scrollToBottom();
}

/* A turn's agent output is a column of blocks: reasoning, tool groups, setup
   rows, then the answer. The answer's label, text and footer form one group so
   that later tool calls (which append their own block to the turn) can never
   land inside the answer and wipe it. */
function addAgentText(html, { ts, turnId, speed } = {}) {
  const turnEl = ensureTurn(turnId);
  const group = h("div", { class: "answer" });
  group.appendChild(h("div", { class: "agent-label", html: `<span class="agent-avatar"></span><span>Agent</span>` }));
  const body = h("div", { class: "agent-text" });
  body.innerHTML = html;
  group.appendChild(body);
  group.appendChild(footEl({ ts, turnId, text: () => body.textContent.trim(), speed }));
  agentBlock(turnEl).appendChild(group);
  scrollToBottom();
  return body;
}

function addNotice(kind, html, turnId) {
  const turnEl = ensureTurn(turnId);
  const n = h("div", { class: `notice notice-${kind}` });
  n.innerHTML = icon(kind === "error" ? "alert" : kind === "warn" ? "alert" : "info") + `<div>${html}</div>`;
  agentBlock(turnEl).appendChild(n);
  scrollToBottom();
  return n;
}

/* ---------------- tool calls ---------------- */
function closeToolGroup() { state.toolGroup = null; }

function toolChip(p, turnId) {
  const turnEl = ensureTurn(turnId);
  if (!state.toolGroup || state.toolGroup.turn !== turnEl) {
    const d = h("details", { class: "disclosure toolgroup" });
    d.innerHTML = `<summary>${icon("caret", "caret")}<span class="label">Tool calls</span>` +
                  `<span class="count"></span><span class="tg-status chip"></span><span class="preview"></span></summary>` +
                  `<div class="body tg-list"></div>`;
    insertBeforeAnswer(turnEl, d);
    state.toolGroup = { turn: turnEl, el: d, list: d.querySelector(".tg-list"), calls: new Map(), preview: "" };
    scrollToBottom();
  }
  const g = state.toolGroup;
  const ev = p.event || "";
  const isStart = ev.startsWith("call_start");
  const failed = !isStart && (p.success === false || ev.includes("error"));
  const args = p.args ?? p.arguments ?? {};
  const previewKey = ["command", "path", "file_path", "url", "query", "pattern", "content"].find((k) => typeof args[k] === "string");
  if (isStart && previewKey) g.preview = String(args[previewKey]).slice(0, 90);

  let row = p.tool_id ? g.calls.get(p.tool_id) : null;
  if (!row) {
    row = h("details", { class: "tool" });
    row.innerHTML = `<summary>${icon("caret", "caret")}<span class="toolname">${escapeHtml(p.tool_name || "tool")}</span>` +
                    `<span class="verb verbrun">Running</span><span class="preview"></span></summary><pre></pre>`;
    g.list.appendChild(row);
    if (p.tool_id) g.calls.set(p.tool_id, row);
  }
  const verb = row.querySelector(".verb");
  if (!isStart) {
    verb.textContent = failed ? "Failed" : p.duration_ms != null ? `Done · ${Math.round(p.duration_ms)}ms` : "Done";
    verb.className = "verb " + (failed ? "verberr" : "verbdone");
  }
  if (previewKey) row.querySelector(".preview").textContent = String(args[previewKey]).slice(0, 90);
  row._args = isStart ? args : (row._args ?? args);
  row.querySelector("pre").textContent = isStart
    ? JSON.stringify({ arguments: args }, null, 2)
    : JSON.stringify({ arguments: row._args ?? {}, result: p }, null, 2);

  g.el.querySelector(".count").textContent = `× ${g.list.children.length}`;
  const status = g.el.querySelector(".tg-status");
  const running = g.list.querySelector(".verbrun");
  const failedRows = g.list.querySelectorAll(".verberr").length;
  if (running) { status.className = "tg-status chip chip-running"; status.innerHTML = `<span class="dot live"></span>Running`; }
  else if (failedRows) { status.className = "tg-status chip chip-danger"; status.textContent = `${failedRows} failed`; }
  else { status.className = "tg-status chip chip-ok"; status.textContent = "Done"; }
  g.el.querySelector(".preview").textContent = g.preview;
  scrollToBottom();
}

/* ---------------- streaming ---------------- */
function startStreaming(turnId, { fromChunk = false } = {}) {
  const body = addAgentText('<span class="cursor"></span>', { turnId });
  body.classList.add("streaming");
  // Live speed for the streaming answer, same estimate as the server's
  // (chars/3): chars and first-chunk timestamp, driven by chunk events.
  // `fromChunk` marks a stream joined mid-answer (reconnect): its start is not
  // the request, so TTFT is not shown for it.
  state.turn = { id: turnId, el: body, turnEl: body.closest(".turn"), text: "", reasoning: "", reasoningEl: null,
                 startedAt: performance.now(), firstChunkAt: null, fromChunk };
  scrollToBottom();
}

/* Live per-chunk speed while an answer streams, in the always-visible answer
   label row; the terminal assistant.message replaces it with the
   server-measured, persisted values in the footer. */
function liveSpeed() {
  const t = state.turn;
  if (!t) return;
  const label = t.turnEl?.querySelector(":scope > .agent-block > .answer > .agent-label");
  if (!label) return;
  const chars = t.text.length;
  let el = label.querySelector(".speed-live");
  if (!chars) { el?.remove(); return; }
  if (!el) { el = h("span", { class: "speed-live" }); label.appendChild(el); }
  const now = performance.now();
  const span = Math.max(1, (now - (t.firstChunkAt ?? now)) / 1000);
  let text = `~${Math.round(chars / 3 / span)} tok/s`;
  if (!t.fromChunk && t.firstChunkAt != null) {
    text += ` · TTFT ${fmtTTFT(Math.max(0, t.firstChunkAt - t.startedAt))}`;
  }
  el.textContent = text;
}

const thinkingEl = () => {
  if ($("thinking")) return;
  const d = h("div", { class: "turn" });
  d.id = "thinking";
  d.innerHTML = `<div class="agent-block"><div class="thinking"><span class="dots"><i></i><i></i><i></i></span>` +
                `<span>Agent is working…</span></div></div>`;
  $("msgs").appendChild(d);
  scrollToBottom();
};

let paintScheduled = false;
function paintStreaming() {
  if (paintScheduled || !state.turn) return;
  paintScheduled = true;
  requestAnimationFrame(() => {
    paintScheduled = false;
    if (!state.turn) return;
    state.turn.el.innerHTML = renderMarkdown(state.turn.text);
    liveSpeed();
    scrollToBottom();
  });
}

function finishStreaming({ discardEmpty = false } = {}) {
  if (!state.turn) return;
  const { text, id, turnEl } = state.turn;
  let el = state.turn.el;
  if (!el.isConnected) {
    el = turnEl.querySelector(":scope > .agent-block > .answer > .agent-text");
    state.turn.el = el;
  }
  if (!text.trim() && discardEmpty) {
    // Failed and cancelled turns already carry their notice; an empty answer
    // box with a Copy button is noise.
    el.closest(".answer")?.remove();
    const block = turnEl.querySelector(":scope > .agent-block");
    if (block && !block.children.length) turnEl.remove();
    state.turn = null;
    state.lastBubble = null;
    return;
  }
  el.classList.remove("streaming");
  el.innerHTML = text.trim() ? renderMarkdown(text) : `<span class="muted">(no text output)</span>`;
  if (text.trim()) el.dataset.streamed = text.trim();
  state.turn = null;
  state.lastBubble = { id, el };
}

/* Replace whatever speed chip a footer shows with the server-measured values
   (terminal assistant.message); an absent `speed` means "not measured" (the
   stream was lost and the turn was recovered by polling), so clear it. */
function setAnswerSpeed(answerEl, speed) {
  const foot = answerEl?.querySelector(":scope > .msg-foot");
  if (foot) {
    foot.querySelectorAll(".speed").forEach((n) => n.remove());
    const el = speedEl(speed);
    if (el) foot.insertBefore(el, foot.querySelector(".copy"));
  }
  // The live chip in the label row has served its purpose either way.
  answerEl?.querySelectorAll(".speed-live").forEach((n) => n.remove());
}

function applyEvent(ev, { replay = false } = {}) {
  if (ev.seq <= state.lastSeq) return;
  state.lastSeq = ev.seq;
  const p = ev.payload || {};
  if (ev.type !== "tool" && ev.type !== "chunk" && ev.type !== "reasoning"
      && ev.type !== "turn.recovering") closeToolGroup();
  switch (ev.type) {
    case "user.message":
      addUserBubble(p.content || "", ev.created_at, ev.turn_id,
                    { replay, attachments: p.attachments || [] });
      if (!replay && !state.turn) thinkingEl();
      break;
    case "user.steered":
      addSteerBubble(p.content || "", ev.created_at, ev.turn_id);
      break;
    case "turn.start":
      if (state.turn) finishStreaming();
      startStreaming(ev.turn_id);
      if (!replay) { setRunning(true); setThreadAgentState("running"); }
      break;
    case "chunk": {
      if (!state.turn) startStreaming(ev.turn_id, { fromChunk: true });
      const t = state.turn;
      // A tool group or reasoning block may have been inserted between the
      // chunks; the answer keeps its own body, so find it again.
      if (!t.el.isConnected) {
        const turnEl = ensureTurn(ev.turn_id);
        t.el = turnEl.querySelector(":scope > .agent-block > .answer > .agent-text");
        t.el.classList.add("streaming");
        t.turnEl = turnEl;
      }
      t.text += p.content || "";
      if (t.firstChunkAt == null) t.firstChunkAt = performance.now();
      paintStreaming();
      break;
    }
    case "reasoning": {
      // Model reasoning on its own channel: a collapsed block above the answer.
      if (!p.content) break;
      if (!state.turn) startStreaming(ev.turn_id);
      const t = state.turn;
      if (!t.reasoningEl) {
        const d = h("details", { class: "disclosure thinkblock" });
        d.innerHTML = `<summary>${icon("caret", "caret")}<span>Thinking</span><span class="tb-count"></span></summary><pre class="tb-text"></pre>`;
        // Reasoning always sits directly above the answer it produced.
        insertBeforeAnswer(t.el.closest(".turn"), d);
        t.reasoningEl = d;
        t.reasoningPre = d.querySelector(".tb-text");
        t.reasoningCount = d.querySelector(".tb-count");
      }
      t.reasoning += p.content;
      t.reasoningPre.append(p.content);
      t.reasoningCount.textContent = `· ${t.reasoning.length} chars`;
      scrollToBottom();
      break;
    }
    case "tool": toolChip(p, ev.turn_id); break;
    case "thread.skills": {
      addNotice("warn", `Some bound skills are missing: ${escapeHtml(p.log_tail || "check Settings → Skills")}`, ev.turn_id);
      break;
    }
    case "sandbox.setup": {
      const d = h("details", { class: "setuprow" });
      d.innerHTML = `<summary><span class="ss-step">${escapeHtml(p.step || "setup")}</span>` +
                    `<span class="${p.ok ? "ss-ok" : "ss-err"}">${p.ok ? "✓" : "✗"}</span>` +
                    (p.exit_code != null ? `<span class="ss-code">exit ${p.exit_code}</span>` : "") +
                    `</summary>` + (p.log_tail ? `<pre>${escapeHtml(p.log_tail)}</pre>` : "");
      insertBeforeAnswer(ensureTurn(ev.turn_id), d);
      if (p.step === "sandbox") applySandboxRow(p);
      scrollToBottom();
      break;
    }
    case "assistant.message": {
      const full = p.content || "";
      // The streamed answer's group, before finishStreaming() drops the handle:
      // its footer is where the live chip is replaced by the measured one.
      const streamed = state.turn && state.turn.id === ev.turn_id ? state.turn.el.closest(".answer") : null;
      if (streamed) finishStreaming();
      const prev = state.lastBubble && state.lastBubble.id === ev.turn_id ? state.lastBubble.el : null;
      if (full.trim() && (!prev || prev.dataset.streamed !== full.trim())) {
        if (prev) {
          prev.innerHTML = renderMarkdown(full);
          prev.dataset.streamed = full.trim();
        } else {
          addAgentText(renderMarkdown(full), { ts: ev.created_at, turnId: ev.turn_id, speed: p.speed });
        }
      } else if (!prev && full.trim()) {
        addAgentText(renderMarkdown(full), { ts: ev.created_at, turnId: ev.turn_id, speed: p.speed });
      }
      setAnswerSpeed(streamed || prev?.closest(".answer"), p.speed);
      setRunning(false);
      if (!replay) setThreadAgentState("idle");
      break;
    }
    case "turn.complete":
      if (state.turn) finishStreaming();
      setRunning(false);
      if (!replay) setThreadAgentState("idle");
      break;
    case "turn.error": {
      // A retryable error means the event stream was interrupted while the
      // turn kept running: the result is still being polled, so this is not a
      // terminal failure and the composer must stay locked.
      if (p.retryable) {
        addNotice("warn", escapeHtml(p.error || JSON.stringify(p)), ev.turn_id);
        break;
      }
      if (state.turn) finishStreaming({ discardEmpty: true });
      addNotice("error", escapeHtml(p.error || JSON.stringify(p)), ev.turn_id);
      setRunning(false);
      if (!replay) setThreadAgentState("error");
      break;
    }
    case "turn.recovering":
      // The sandbox dropped our subscription (it could not keep up with the
      // token stream); the turn itself is still running there. Say so, and
      // keep the "running" state so the composer stays locked until the real
      // terminal event arrives.
      addNotice("warn", escapeHtml(p.error || "Event stream interrupted; still polling the turn…"), ev.turn_id);
      setRunning(true);
      if (!replay) setThreadAgentState("running");
      break;
    case "turn.cancelled":
      if (state.turn) finishStreaming({ discardEmpty: true });
      addNotice("muted", "Cancelled.", ev.turn_id);
      setRunning(false);
      if (!replay) setThreadAgentState("idle");
      break;
    case "thread.archived":
      addNotice("muted", "Thread archived — the sandbox was destroyed.", ev.turn_id);
      setRunning(false);
      markThreadArchived(ev.thread_id);
      refreshThreads();
      break;
    case "thread.titled":
      // The control plane named the thread from its first turn: no bubble,
      // just the new name in the sidebar and the header.
      if (p.title) {
        if (state.currentId === ev.thread_id) {
          state.currentTitle = p.title;
          $("sb-title").textContent = p.title;
          document.title = `${p.title} · ankacloud`;
          if (state.currentThread) state.currentThread.title = p.title;
          renderThreadHeader(state.currentThread || { title: p.title });
        }
        refreshThreads();
      }
      break;
    case "home.reset": {
      state.turn = null; state.toolGroup = null; state.lastBubble = null;
      $("msgs").innerHTML = "";
      addNotice("muted", "New session — previous context cleared, memory kept.");
      setRunning(false);
      if (!replay) setThreadAgentState("idle");
      refreshThreads();
      break;
    }
  }
}

/* A sandbox row records what the sandbox was created with; refresh the
   status bar so it does not show a dead sandbox id until the next load. */
function applySandboxRow(p) {
  const cur = state.currentId;
  if (!cur || cur === HOME_ID) return;
  const tail = p.log_tail || "";
  const m = /sandbox_id=(\S+)/.exec(tail);
  if (!m) return;
  // "provider=<name> (<kind>)" — the header shows the name next to the state,
  // and the row is the first place it arrives for a sandbox this page just
  // created (the thread list only refreshes on a full reload).
  const prov = /provider=(.+?) \(/.exec(tail);
  const row = state.threads.find((x) => x.id === cur);
  for (const t of [row, state.currentThread]) {
    if (!t) continue;
    t.sandbox_id = m[1];
    t.sandbox_state = "running";
    if (prov) t.sandbox_provider_name = prov[1];
  }
  if (state.route.name === "threads" && cur === state.currentId && state.currentThread) renderThreadHeader(state.currentThread);
}

/* ---------------- composer ---------------- */
function clearPendingImages() {
  if (!state.pendingImages.length) return;
  state.pendingImages = [];
  renderPendingImages();
}

function renderPendingImages() {
  const box = $("attachments");
  if (!box) return;
  box.innerHTML = "";
  state.pendingImages.forEach((img, index) => {
    const thumb = h("div", { class: "attach-thumb" });
    thumb.appendChild(h("img", { src: img.dataUrl, alt: img.name }));
    const remove = h("button", { class: "attach-remove", type: "button",
                                 title: "Remove image", "aria-label": "Remove image", text: "×" });
    remove.onclick = () => {
      state.pendingImages.splice(index, 1);
      renderPendingImages();
      updateComposer();
    };
    thumb.appendChild(remove);
    box.appendChild(thumb);
  });
  box.hidden = state.pendingImages.length === 0;
}

function readFileDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(reader.error || new Error("Could not read file"));
    reader.readAsDataURL(file);
  });
}

async function addImageFiles(fileList) {
  const files = [...(fileList || [])];
  for (const file of files) {
    if (!ALLOWED_IMAGE_TYPES.has(file.type)) {
      toast(`${file.name || "File"} is not a PNG, JPEG, WebP or GIF image`, "error");
      continue;
    }
    if (file.size > MAX_IMAGE_BYTES) {
      toast(`${file.name || "Image"} is larger than 8 MB`, "error");
      continue;
    }
    if (state.pendingImages.length >= MAX_IMAGES) {
      toast(`Up to ${MAX_IMAGES} images per message`, "error");
      break;
    }
    try {
      const dataUrl = await readFileDataUrl(file);
      state.pendingImages.push({ name: file.name || "image", mime: file.type, size: file.size, dataUrl });
    } catch (e) {
      toast(e.message || "Could not read the image", "error");
    }
  }
  renderPendingImages();
  updateComposer();
  $("input")?.focus();
}

async function send() {
  const text = $("input").value.trim();
  const images = state.pendingImages.slice();
  if ((!text && !images.length) || !state.currentId || state.sending || $("send").disabled) return;
  state.sending = true;
  updateComposer();
  $("input").value = ""; autosize();
  clearPendingImages();
  const restore = () => {
    $("input").value = text; autosize();
    state.pendingImages = images;
    renderPendingImages();
  };
  try {
    if (state.running) {
      if (images.length) {
        restore();
        toast("Images can only be sent with a new message, not as a steer", "error");
        return;
      }
      // Steer the active turn: no new turn starts and the event stream draws
      // the accepted message inside the current turn.
      try {
        await api(`/api/threads/${state.currentId}/steer`, { method: "POST", body: JSON.stringify({ content: text }) });
        return;
      } catch (e) {
        if (e.status !== 409) {
          restore();
          toast(e.message, "error");
          refreshThreads();
          return;
        }
        // The turn ended between the click and the steer: send it as a message.
      }
    }
    const first = text.split(/\s/, 1)[0].split("@", 1)[0];
    const homeReset = !images.length && state.currentId === HOME_ID && (first === "/clear" || first === "/reset");
    const body = { content: text };
    if (images.length) body.images = images.map((i) => ({ name: i.name, data: i.dataUrl }));
    try {
      await api(`/api/threads/${state.currentId}/messages`, { method: "POST", body: JSON.stringify(body) });
      if (!homeReset) { setRunning(true); setThreadAgentState("running"); thinkingEl(); }
      refreshThreads();
    } catch (e) {
      restore();
      toast(e.status === 409 ? "This thread is busy running a task" : e.message, "error");
      refreshThreads();
    }
  } finally {
    state.sending = false;
    updateComposer();
  }
}

function autosize() {
  const el = $("input");
  const border = el.offsetHeight - el.clientHeight;
  el.style.height = "auto";
  el.style.height = Math.min(el.scrollHeight + border, 220) + "px";
}

$("send").onclick = send;
$("attach").onclick = () => $("image-input").click();
$("image-input").addEventListener("change", (e) => {
  const el = e.target;
  addImageFiles(el.files);
  el.value = "";
});
$("composer").addEventListener("dragover", (e) => {
  if (![...(e.dataTransfer?.types || [])].includes("Files")) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = "copy";
});
$("composer").addEventListener("drop", (e) => {
  const files = e.dataTransfer?.files;
  if (!files || !files.length) return;
  e.preventDefault();
  addImageFiles(files);
});
$("input").addEventListener("paste", (e) => {
  const items = [...(e.clipboardData?.items || [])];
  const files = items.filter((it) => it.kind === "file" && it.type.startsWith("image/"))
    .map((it) => it.getAsFile()).filter(Boolean);
  if (!files.length) return;
  e.preventDefault();
  addImageFiles(files);
});
$("cancel").onclick = async () => {
  if (!state.currentId) return;
  try { await api(`/api/threads/${state.currentId}/cancel`, { method: "POST", body: "{}" }); }
  catch (e) { toast(e.message, "error"); }
};
$("input").addEventListener("keydown", (e) => {
  // Ignore the Enter that commits an IME composition (keyCode 229 covers Safari).
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
    e.preventDefault();
    if (!$("send").disabled) send();
  }
});
$("input").addEventListener("input", autosize);

$("btn-reset").onclick = async () => {
  if (state.currentId !== HOME_ID) return;
  const ok = await showModal({
    title: "New session",
    body: `Stop what ${HOME_NAME} is doing and start a fresh session? Long-term memory is kept.`,
    okText: "New session",
  });
  if (!ok) return;
  try { await api(`/api/threads/${HOME_ID}/reset`, { method: "POST", body: "{}" }); }
  catch (e) { toast(e.message, "error"); }
};

$("thread-menu").onclick = (e) => {
  const t = state.currentThread;
  if (!t) return;
  const items = [
    { label: "Rename", icon: "pencil", onClick: () => renameThread(t) },
    { label: "Skills…", icon: "skills", onClick: () => openThreadSkills(t) },
    { label: "MCP servers…", icon: "plug", onClick: () => openThreadMcp(t) },
    { label: "Copy link", icon: "external", onClick: () => copyThreadLink(t.id) },
  ];
  if (t.sandbox_id && (t.sandbox_state === "running" || t.sandbox_state === "paused")) {
    items.push({ label: "Open sandbox port…", icon: "external", onClick: () => openPortDialog(t.id) });
  }
  if (t.id !== HOME_ID && !t.archived_at) {
    items.push({ sep: true }, { label: "Archive thread", icon: "archive", danger: true, onClick: () => archiveThread(t.id) });
  }
  openMenu(e.currentTarget, items);
};

async function openPortDialog(threadId) {
  let initial = $("portal-port").value || "8000";
  for (;;) {
    const port = await showModal({
      title: "Open sandbox port",
      body: "Opens a port the agent started inside its sandbox (for example a dev server on 8000).",
      input: initial,
      okText: "Open",
    });
    if (port === null) return;
    const n = Number(String(port).trim());
    if (Number.isInteger(n) && n >= 1 && n <= 65535) {
      $("portal-port").value = String(n);
      const t = token ? "?t=" + encodeURIComponent(token) : "";
      window.open(`/portal/${threadId}/${n}/${t}`, "_blank");
      return;
    }
    toast("Port must be a number between 1 and 65535", "error");
    initial = String(port);
  }
}

/* Bind skills to one thread: its sandbox gets those files, and every later
   turn is told to use them. Only usable skills are offered: the rest are never
   mounted (mounted_names knows usable names) and the API rejects them. */
async function openThreadSkills(t) {
  const skills = (await loadSkills()).filter((sk) => !sk.error);
  if (!skills.length) { toast("No usable skills yet — add one in Settings → Skills"); return; }
  const bound = new Set(t.skills || []);
  const usesAll = !bound.size && state.bindingMode && state.bindingMode.default_bind;
  const limit = state.bindingMode ? state.bindingMode.default_bind_max : 0;
  const body = document.createElement("div");
  body.className = "hint";
  body.textContent = usesAll
    ? `This thread has no binding, so its sandbox mounts every skill (${skills.length} ≤ ${limit}). Tick a subset to mount only those.`
    : bound.size
      ? `This thread mounts only the ticked skills; the rest are not pushed into its sandbox. Untick everything to mount none.`
      : `More than ${limit} skills, so this thread mounts none until you pick. Untick everything to keep it at none.`;
  const ok = await showModal({
    title: `Skills for “${t.title}”`, body, okText: "Save",
    extra: { label: "Skills", options: skills.map((sk) => ({ value: sk.name, label: sk.name, desc: sk.description || "", checked: bound.has(sk.name) || usesAll })) },
  });
  if (!ok) return;
  let picked = [...$("modal-extra").querySelectorAll("input[type=checkbox]")].filter((el) => el.checked).map((el) => el.value);
  if (usesAll && picked.length === skills.length) picked = [];
  try {
    await api(`/api/threads/${encodeURIComponent(t.id)}`, { method: "PATCH", body: JSON.stringify({ skills: picked }) });
    // Empty means unbound, and unbound is only "every skill" while the
    // catalog fits the limit; above it, unbound mounts nothing.
    const fallback = state.bindingMode && state.bindingMode.default_bind
      ? "No binding: this thread mounts every skill" : "No skills: this thread mounts none";
    toast(picked.length ? `This thread mounts: ${picked.join(", ")}` : fallback);
    refreshThreads();
  } catch (e) { toast(e.message, "error"); }
}

/* MCP servers for one thread: a subset of the enabled servers, or all of them. */
async function openThreadMcp(t) {
  const servers = (await loadMcpServers()).filter((s) => s.enabled);
  if (!servers.length) { toast("No MCP servers yet — add one in Settings → MCP servers first"); return; }
  const bound = new Set(t.mcp_servers || []);
  const usesAll = !bound.size;
  const body = document.createElement("div");
  body.className = "hint";
  body.textContent = usesAll
    ? "This thread has no binding, so its sandbox gets every enabled MCP server. Tick a subset to pin it down."
    : "Pinned to the ticked servers only. Untick everything to fall back to every enabled server.";
  const ok = await showModal({
    title: `MCP servers for “${t.title}”`, body, okText: "Save",
    extra: { label: "Servers", options: servers.map((s) => ({
      value: s.name, label: s.name,
      desc: `${s.transport} · ${s.transport === "http" ? s.url : s.command}`,
      checked: bound.has(s.name) || usesAll })) },
  });
  if (!ok) return;
  let picked = [...$("modal-extra").querySelectorAll("input[type=checkbox]")].filter((el) => el.checked).map((el) => el.value);
  if (usesAll && picked.length === servers.length) picked = [];
  try {
    await api(`/api/threads/${encodeURIComponent(t.id)}`, { method: "PATCH", body: JSON.stringify({ mcp_servers: picked }) });
    toast(picked.length ? `Thread now uses: ${picked.join(", ")}` : "Every enabled MCP server");
    refreshThreads();
  } catch (e) { toast(e.message, "error"); }
}

/* ==========================================================================
   Settings
   ========================================================================== */

const settingsState = { projects: null, providers: null, skills: null, memory: null, memoryTab: "memory" };

function renderSettingsNav(active) {
  const nav = $("settings-nav");
  nav.innerHTML = `<div class="nav-section">Settings</div>` +
    SETTINGS_SECTIONS.map((s) =>
      `<a href="#/settings/${s.id}" class="${s.id === active ? "active" : ""}">${icon(s.icon)}<span>${escapeHtml(s.label)}</span></a>`
    ).join("");
}

async function openSettingsSection(sectionId) {
  const pane = $("settings-pane");
  pane.innerHTML = `<div class="pane-inner"><div class="hint">Loading…</div></div>`;
  const meta = $("settings-meta");
  meta.textContent = "";
  const section = SETTINGS_SECTIONS.find((x) => x.id === sectionId);
  $("settings-title").textContent = section ? section.label : "Settings";
  const builder = {
    general: renderGeneralSettings,
    sandbox: renderSandboxSettings,
    projects: renderProjectsSettings,
    providers: renderProvidersSettings,
    skills: renderSkillsSettings,
    mcp: renderMcpSettings,
    telegram: renderTelegramSettings,
    notifications: renderNotificationSettings,
    memory: renderMemorySettings,
    github: renderGithubSettings,
    security: renderSecuritySettings,
  }[sectionId] || renderGeneralSettings;
  try {
    await builder(pane, meta);
  } catch (e) {
    pane.innerHTML = "";
    pane.appendChild(h("div", { class: "pane-inner" },
      h("div", { class: "notice notice-error", html: `${icon("alert")}<div>${escapeHtml(e.message)}</div>` })));
  }
}

/* The settings top bar already names the section; the pane adds only what it
   does, plus its actions. */
function pageHead(sub, ...actions) {
  return h("div", { class: "page-head" },
    h("div", {}, sub ? h("p", { text: sub }) : null),
    actions.length ? h("div", { class: "actions" }, ...actions) : null);
}

function card(title, sub, ...body) {
  return h("div", { class: "card" },
    title ? h("div", { class: "card-head" }, h("h3", { text: title }), sub ? h("span", { class: "sub", text: sub }) : null) : null,
    h("div", { class: "card-body" }, ...body));
}

function emptyCard(html) { return h("div", { class: "empty-card", html }); }

function paneInner(pane, ...children) {
  pane.innerHTML = "";
  const inner = h("div", { class: "pane-inner" }, ...children);
  pane.appendChild(inner);
  return inner;
}

/* ---------------- General ---------------- */
async function renderGeneralSettings(pane, meta) {
  const health = await api("/api/health").catch(() => null);
  meta.textContent = health ? `v${health.version}` : "";
  const themePref = currentThemePref();
  const seg = h("div", { class: "seg", role: "group", "aria-label": "Theme" });
  for (const [value, label, ic] of [["system", "System", "monitor"], ["light", "Light", "sun"], ["dark", "Dark", "moon"]]) {
    const b = h("button", { type: "button", dataset: { themeChoice: value }, class: value === themePref ? "active" : "" });
    b.innerHTML = `${icon(ic)}<span>${label}</span>`;
    b.onclick = () => applyTheme(value);
    seg.appendChild(b);
  }

  const prefRow = h("div", { class: "list-row" },
    h("div", { class: "lr-main" },
      h("div", { class: "lr-title", text: "Appearance" }),
      h("div", { class: "lr-sub", "data-theme-note": "", text: themePref === "system" ? "Following your system setting." : `Always ${themePref}.` })),
    seg);

  const archivedToggle = h("input", { type: "checkbox", checked: state.showArchived });
  archivedToggle.onchange = () => {
    state.showArchived = archivedToggle.checked;
    try { localStorage.setItem("ankacloud.showArchived", archivedToggle.checked ? "1" : "0"); } catch {}
    state.loaded = PAGE_SIZE;
    refreshThreads();
  };
  const archivedRow = h("div", { class: "list-row" },
    h("div", { class: "lr-main" },
      h("div", { class: "lr-title", text: "Show archived threads" }),
      h("div", { class: "lr-sub", text: "Archived threads are folded into their own group in the sidebar." })),
    h("label", { class: "check" }, archivedToggle));

  const shortcuts = [
    ["New thread", ["N"]], ["Search threads", ["/"]], ["Send message", ["Ctrl/⌘", "↵"]],
    ["New line", ["↵"]], ["Close menu / dialog", ["Esc"]],
  ];
  const keyRow = h("div", { class: "card-body tight" }, shortcuts.map(([label, keys]) =>
    h("div", { class: "list-row" },
      h("div", { class: "lr-main" }, h("div", { class: "lr-title", text: label })),
      h("div", { class: "row", style: "gap:4px" }, keys.map((k) => h("kbd", { text: k }))))));

  paneInner(pane,
    pageHead("Appearance, sidebar behaviour and keyboard shortcuts."),
    card("Interface", null, prefRow, archivedRow),
    h("div", { class: "card" }, h("div", { class: "card-head" }, h("h3", { text: "Keyboard shortcuts" })), keyRow),
    card("About", null,
      h("div", { class: "list-row" },
        h("div", { class: "lr-main" },
          h("div", { class: "lr-title", text: "ankacloud" }),
          h("div", { class: "lr-sub", text: health ? `Control plane v${health.version} · healthy` : "Control plane unreachable" }))),
      h("div", { class: "hint", text: "Each thread runs an ankaloop agent inside its own sandbox (E2B by default, or a local Docker container); idle sandboxes pause automatically and resume on the next message." })));
}

/* ---------------- Projects ---------------- */
function parseEnvText(text) {
  const env = {};
  for (const line of text.split("\n")) {
    const t = line.trim();
    if (!t || t.startsWith("#")) continue;
    const i = t.indexOf("=");
    if (i <= 0) throw new Error(`Bad env line: ${t}`);
    env[t.slice(0, i).trim()] = t.slice(i + 1);
  }
  return env;
}

async function renderSandboxSettings(pane, meta) {
  // Which sandbox runtime a thread's sandbox runs on: the provider catalog
  // drives the form, and the shared timing/size settings apply to all of them.
  const [catalog, providersRes, settings] = await Promise.all([
    api("/api/sandbox-providers/catalog").catch(() => ({ kinds: [] })),
    api("/api/sandbox-providers").catch(() => ({ providers: [] })),
    api("/api/settings/sandbox").catch(() => null),
  ]);
  const providers = providersRes.providers || [];
  meta.textContent = `${providers.length} provider${providers.length === 1 ? "" : "s"}`;
  const list = h("div", { class: "card-body tight" });
  const def = (kind) => catalog.kinds.find((k) => k.kind === kind);
  if (!providers.length) {
    list.appendChild(emptyCard(
      "<strong>No sandbox providers yet.</strong><br>" +
      "Sandboxes run on the E2B settings in the control-plane env by default. " +
      "Add a provider to switch runtimes — Docker runs them on this machine with no account at all; " +
      "Luxor, Runta, GMI Cloud, InstaBox, Tensorlake, Sandcovery and a self-hosted E2B also work."));
  }
  for (const v of providers) {
    const spec = def(v.kind);
    const actions = h("div", { class: "lr-actions" });
    if (!v.is_default) {
      const md = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Make default" });
      md.onclick = async () => {
        try { await api(`/api/sandbox-providers/${v.id}`, { method: "PUT", body: JSON.stringify({ is_default: true }) }); }
        catch (e) { toast(e.message, "error"); }
        renderSandboxSettings(pane, $("settings-meta"));
      };
      actions.appendChild(md);
    }
    const edit = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Edit" });
    edit.onclick = () => openSandboxProviderEditor(pane, v, spec, catalog.kinds);
    const del = h("button", { class: "btn btn-ghost btn-sm btn-danger-ghost", type: "button", title: "Delete", html: icon("trash") });
    del.onclick = async () => {
      const ok = await showModal({ title: "Delete sandbox provider", body: `Delete ${v.name}? Refused while a project or a live thread uses it.`, okText: "Delete", okClass: "danger" });
      if (!ok) return;
      try { await api(`/api/sandbox-providers/${v.id}`, { method: "DELETE" }); renderSandboxSettings(pane, $("settings-meta")); }
      catch (e) { toast(e.message, "error"); }
    };
    actions.append(edit, del);
    const caps = (spec ? spec.capabilities : [])
      .map((c) => `<span class="chip" title="${escapeHtml(CAP_LABELS[c] || c)}">${escapeHtml(c)}</span>`).join(" ");
    const keyLen = v.settings && v.settings.api_key && v.settings.api_key.len;
    const needsKey = !!(spec && (spec.settings || []).some((s) => s.secret));
    list.appendChild(h("div", { class: "list-row" },
      h("div", { class: "lr-main" },
        h("div", { class: "lr-title" }, h("span", { text: v.name }),
          h("span", { class: "chip chip-accent", text: v.label || (spec ? spec.label : v.kind) }),
          v.verified === false
            ? h("span", { class: "chip chip-warn", title: "Not tested end to end by ankacloud", text: "unverified" })
            : h("span", { class: "chip chip-ok", title: "Tested end to end", text: "verified" }),
          v.is_default ? h("span", { class: "chip chip-accent", text: "default" }) : null),
        h("div", { class: "lr-sub", text: `kind ${v.kind} · ${needsKey ? `key ${keyLen ? `stored (${keyLen} chars)` : "env"}` : "no credentials"}` }),
        h("div", { class: "lr-sub chips", html: caps })),
      actions));
  }
  const addBtn = h("button", { class: "btn btn-primary", type: "button", html: `${icon("plus")}<span>New provider</span>` });
  addBtn.onclick = () => openSandboxProviderEditor(pane, null, catalog.kinds[0], catalog.kinds);
  const capHint = h("div", { class: "help", html:
    "Capabilities come from the provider itself: a runtime without <code>pause</code> has its idle sandboxes killed " +
    "(the next message recreates them from the session backup), and one without <code>network_rules</code> receives " +
    "project secrets as environment variables instead of provider-side injection." });

  const timing = h("div", { class: "card-body" });
  const fields = settings ? settings.fields.map((f) => {
    const inp = h("input", { class: "input", type: "number", min: "0",
      value: settings.values[f.key] ?? "", "data-key": f.key, "data-source": settings.sources[f.key] });
    return h("div", { class: "field" }, h("label", { text: f.label }), inp,
      h("div", { class: "help", text: f.help +
        (settings.sources[f.key] === "env" ? " (falls back to the control-plane env — saving sets it here)" : "") }));
  }) : [h("div", { class: "hint", text: "Loading…" })];
  timing.append(...fields);
  const saveTiming = h("button", { class: "btn btn-primary", type: "button", text: "Save sandbox settings" });
  saveTiming.onclick = async () => {
    const body = {};
    for (const inp of timing.querySelectorAll("input[data-key]")) body[inp.dataset.key] = inp.value === "" ? null : Number(inp.value);
    try { await api("/api/settings/sandbox", { method: "PUT", body: JSON.stringify(body) }); toast("Sandbox settings saved"); }
    catch (e) { toast(e.message, "error"); }
  };
  paneInner(pane,
    pageHead("Which runtime runs each thread's sandbox, and how long sandboxes live. Add providers to move off the environment's E2B settings.",
      addBtn),
    h("div", { class: "card" }, list),
    capHint,
    h("div", { class: "card" }, h("div", { class: "card-head" }, h("h3", { text: "Sandbox lifecycle & size" })),
      timing, h("div", { class: "card-body actions" }, saveTiming)));
}

const CAP_LABELS = {
  pause: "pause / resume idle sandboxes",
  files: "sandbox file API",
  fs_home: "files API covers the home dir",
  ports: "expose sandbox ports",
  shell_sudo: "run commands as root",
  exec_env: "per-command env vars",
  resize: "extend sandbox lifetime",
  sizing: "size vCPU / RAM per thread",
  templates: "start from a named template",
  network_rules: "provider-side credential injection",
};

function openSandboxProviderEditor(pane, v, spec, catalogKinds) {
  // Two shapes:
  //  - a verified provider (v.kind in the catalog, or a new one picked from it):
  //    the form asks for the API key only; the rest lives under "Advanced".
  //  - a custom provider (v.verified === false, or "add a custom one"): based
  //    on a verified kind but never presented as tested, every field exposed.
  const kinds = catalogKinds || [];
  const isCustom = !!(v && v.verified === false) || (!v && !!spec && !!spec.custom);
  const fields = {};
  const field = (label, ...nodes) => h("div", { class: "field" }, h("label", { text: label }), ...nodes);

  const body = h("div", { class: "editor-form" });

  if (v) {
    body.appendChild(h("div", { class: "grid-2" },
      field("Name", fields.name = h("input", { class: "input", value: v.name, autocomplete: "off" })),
      field("Provider", h("input", { class: "input", value: v.label || v.kind, disabled: true }))));
  } else {
    // Pick the base kind first: it decides which settings the form has.
    // Only a kind with a compatible self-hosted implementation has a custom
    // variant (E2B: its API is the de-facto standard; Luxor/Runta: none).
    const options = [
      ...kinds.map((k) => ({ value: k.kind, label: `${k.label} (verified)`, kind: k })),
      ...kinds.filter((k) => k.customizable)
        .map((k) => ({ value: "custom:" + k.kind, label: `${k.label} (custom)`, kind: k })),
    ];
    const initial = spec ? (spec.custom ? "custom:" + spec.kind : spec.kind) : (options[0] && options[0].value);
    const kindSelect = h("select", { class: "input" }, options.map((o) =>
      h("option", { value: o.value, text: o.label, selected: o.value === initial })));
    kindSelect.onchange = () => {
      // Rebuild the whole dialog: settings differ per kind.
      const [base, custom] = kindSelect.value.startsWith("custom:")
        ? [kindSelect.value.slice(7), true] : [kindSelect.value, false];
      close();
      const next = kinds.find((k) => k.kind === base);
      openSandboxProviderEditor(pane, null, next && { ...next, custom }, kinds);
      // keep the name the user already typed
      const nameInput = document.querySelector(".modal-body input");
      if (nameInput && fields._typedName) nameInput.value = fields._typedName;
    };
    fields.kindSelect = kindSelect;
    body.appendChild(h("div", { class: "grid-2" },
      field("Name", fields.name = h("input", { class: "input", placeholder: "luxor", autocomplete: "off" })),
      field("Provider", kindSelect)));
    fields.name.oninput = () => { fields._typedName = fields.name.value; };
  }

  const activeSpec = v
    ? (v.verified === false ? { ...(kinds.find((k) => k.kind === (v.base_kind || v.kind)) || {}), verified: false } : (kinds.find((k) => k.kind === v.kind) || spec))
    : spec;
  const verified = activeSpec ? activeSpec.verified !== false : false;
  const required = (activeSpec && activeSpec.required) || [];
  const advanced = (activeSpec && activeSpec.advanced) || [];

  if (isCustom) {
    body.appendChild(h("div", { class: "notice notice-warn", html:
      `${icon("alert")}<div><strong>Unverified provider.</strong> ankacloud has not tested this configuration end to end. ` +
      `It runs the same code as the verified ${escapeHtml((activeSpec && activeSpec.label) || "provider")}, so it should behave the same, ` +
      `but we cannot guarantee it — check the API key and watch the first thread.</div>` }));
  }

  const renderSetting = (s) => {
    if (s.row_field) return null;
    // A verified kind talks to its official implementation: its endpoint is
    // fixed, so show it read-only instead of letting an edit be ignored.
    if (s.endpoint && !isCustom) {
      fields[s.key] = h("input", { class: "input", type: "text", disabled: true,
        value: (v && v.settings && v.settings[s.key]) || s.default || "" });
      return field(s.label, fields[s.key],
        h("div", { class: "help", text: `${s.help} Only a custom provider can change this.` }));
    }
    if (s.kind === "bool") {
      fields[s.key] = h("input", { type: "checkbox", checked: (v && v.settings && v.settings[s.key] === "1") || false });
      const node = h("div", {}, h("label", { class: "check" }, fields[s.key], h("span", { text: s.label })),
        s.help ? h("div", { class: "help", text: s.help }) : null);
      toggleNodes[s.key] = node;
      return node;
    }
    if (s.kind === "select") {
      fields[s.key] = h("select", { class: "input" }, s.options.map((o) =>
        h("option", { value: o.value, text: o.label, selected: (v && v.settings && v.settings[s.key]) === o.value })));
    } else {
      fields[s.key] = h("input", { class: "input", type: s.secret ? "password" : s.kind === "int" ? "number" : "text",
        autocomplete: s.secret ? "new-password" : "off",
        placeholder: s.secret && v && v.settings && v.settings[s.key] && v.settings[s.key].len
          ? `stored (${v.settings[s.key].len} chars) — leave blank to keep`
          : (s.default || s.label),
        value: v && v.settings && v.settings[s.key] && !s.secret ? v.settings[s.key] : "" });
    }
    const help = s.help ? h("div", { class: "help", text: s.help }) : null;
    // The template is a picker (the account's templates, each with the
    // machine size it was built with) that still accepts a typed name. GMI
    // has no base-image launch, so there the picker is the only way in.
    if (s.key === "template" && activeSpec && ["e2b", "gmi"].includes(activeSpec.kind)) {
      const datalist = h("datalist", { id: "sandbox-template-options" });
      fields.template.setAttribute("list", "sandbox-template-options");
      fields.template.placeholder = activeSpec.kind === "gmi"
        ? "GMI template id or name (required)"
        : "E2B base image (2 vCPU / 512 MB)";
      templateList = datalist;
      templateHelp = h("div", { class: "help", text: "Loading templates…" });
      return h("div", { class: "field" }, h("label", { text: s.label }),
        fields[s.key], datalist, templateHelp, help);
    }
    return field(s.label, fields[s.key], help);
  };

  // The E2B "template starts `anka serve` itself" toggle only means
  // something once a template is set: hide it while the field is empty.
  const toggleNodes = {};
  const syncTemplateToggle = () => {
    const on = !!((fields.template && fields.template.value) || "").trim();
    for (const node of Object.values(toggleNodes)) node.hidden = !on;
  };

  // E2B fixes a sandbox's size when its template is built, so the size is
  // read off the template rather than entered: show it under the picker and
  // again as a read-only line where the machine size would be.
  let templateList = null;
  let templateHelp = null;
  const showTemplateSize = (size) => {
    if (!templateHelp) return;
    templateHelp.textContent = !size ? "Machine size: from the selected template's build."
      : `Machine size: ${size.cpu} vCPU / ${size.memory_mb} MB — fixed when the template was built.`;
    if (sizeField) sizeField.value = size ? `${size.cpu} vCPU / ${size.memory_mb} MB` : "from the template";
  };
  // A sandbox's size is fixed by its template on E2B and on GMI: show it
  // read-only rather than pretending a project can change it.
  const sizeField = activeSpec && ["e2b", "gmi"].includes(activeSpec.kind)
    ? h("input", { class: "input", disabled: true, value: "from the template" }) : null;

  const loadTemplates = async () => {
    const settings = collectSettings(fields, activeSpec);
    const body = { kind: v ? v.kind : (isCustom ? "custom:" + activeSpec.kind : activeSpec.kind),
                   settings, provider_id: v ? v.id : null };
    try {
      const res = await api("/api/sandbox-providers/templates", { method: "POST", body: JSON.stringify(body) });
      templateList.innerHTML = "";
      for (const t of res.templates || []) {
        const label = `${t.name} — ${t.cpu} vCPU / ${t.memory_mb} MB` + (t.build_status !== "ready" ? ` (${t.build_status})` : "");
        templateList.appendChild(h("option", { value: t.name, label }));
      }
      const current = ((fields.template && fields.template.value) || "").trim();
      const match = (res.templates || []).find((t) => t.name === current || t.id === current || (t.names || []).includes(current));
      showTemplateSize(match || null);
    } catch (e) {
      if (templateHelp) templateHelp.textContent = `Could not list templates: ${e.message}`;
    }
  };
  const refreshTemplateSize = async () => {
    const name = ((fields.template && fields.template.value) || "").trim();
    if (!name || !v) { showTemplateSize(null); return; }
    try {
      const res = await api(`/api/sandbox-providers/${v.id}/template-size?name=${encodeURIComponent(name)}`);
      showTemplateSize(res.size || null);
    } catch { showTemplateSize(null); }
  };

  const allSettings = (activeSpec && activeSpec.settings) || [];
  // Verified: only the required settings up front, the rest collapsed.
  // Custom: everything up front.
  const upfront = isCustom ? allSettings : allSettings.filter((s) => required.includes(s.key) || s.row_field);
  const rest = allSettings.filter((s) => !upfront.includes(s));

  for (const s of upfront) {
    const node = renderSetting(s);
    if (node) body.appendChild(node);
  }
  if (rest.length) {
    const details = h("details", { class: "advanced" },
      h("summary", { text: isCustom ? "All settings" : "Advanced settings" }));
    for (const s of rest) {
      const node = renderSetting(s);
      if (node) details.appendChild(node);
    }
    body.appendChild(details);
  }
  syncTemplateToggle();
  if (fields.template) {
    fields.template.addEventListener("input", syncTemplateToggle);
    fields.template.addEventListener("input", () => showTemplateSize(null));
    fields.template.addEventListener("change", refreshTemplateSize);
  }
  if (sizeField) body.appendChild(field("Machine size", sizeField,
    h("div", { class: "help", text: `${activeSpec.label} fixes a sandbox's vCPU and RAM when its `
      + "template is built; it cannot be chosen per sandbox. Build another template for another size." })));
  if (templateList) loadTemplates();

  const defaultSetting = allSettings.find((s) => s.row_field);
  if (defaultSetting) {
    fields[defaultSetting.key] = h("input", { type: "checkbox", checked: v ? !!v.is_default : !isCustom });
    body.appendChild(h("label", { class: "check" }, fields[defaultSetting.key],
      h("span", { text: defaultSetting.label })));
  }

  fields._storedSecret = null;
  for (const s of allSettings) {
    if (s.secret && v && v.settings && v.settings[s.key] && v.settings[s.key].len) {
      fields._storedSecret = v.settings[s.key];
    }
  }

  const err = h("div", { class: "inline-error" });
  // A provider that needs no credential (Docker) still gets a connection
  // check; there is just nothing to type in first.
  const needsKey = allSettings.some((s) => s.secret);
  const ping = h("button", { class: "btn btn-outline btn-sm", type: "button",
    html: `${icon("cube")}<span>${needsKey ? "Check API key" : "Test connection"}</span>` });
  ping.onclick = async () => {
    err.textContent = "";
    const settings = collectSettings(fields, activeSpec);
    if (needsKey && !settings.api_key) { err.textContent = "Enter an API key first"; return; }
    ping.disabled = true;
    try {
      const kind = v ? v.kind : (isCustom ? "custom:" + activeSpec.kind : activeSpec.kind);
      const path = v ? `/api/sandbox-providers/${v.id}/ping` : "/api/sandbox-providers/ping";
      const res = await api(path, { method: "POST", body: JSON.stringify({ kind, settings }) });
      toast(`${needsKey ? "Key OK" : "Connection OK"} — ${res.detail}`);
    } catch (e) { err.textContent = e.message; }
    finally { ping.disabled = false; }
  };
  // The error can be a full sentence; wrapping drops it to its own line
  // instead of squeezing the button to zero width beside it.
  body.appendChild(h("div", { class: "row", style: "flex-wrap: wrap" }, h("div", { class: "grow" }, ping), err));

  const save = h("button", { class: "btn btn-primary", type: "button",
    text: v ? "Save provider" : (isCustom ? "Create unverified provider" : "Create provider") });
  save.onclick = async () => {
    err.textContent = "";
    if (!fields.name || !fields.name.value.trim()) { err.textContent = "Name is required"; return; }
    const settings = collectSettings(fields, activeSpec);
    const payload = { name: fields.name.value.trim(), settings };
    if (v) {
      // kind is immutable; the PUT only carries settings/name/default
    } else {
      payload.kind = activeSpec.kind;
      if (isCustom) payload.custom = true;
    }
    if (defaultSetting) payload.settings[defaultSetting.key] = fields[defaultSetting.key].checked ? "1" : "0";
    try {
      if (v) await api(`/api/sandbox-providers/${v.id}`, { method: "PUT", body: JSON.stringify(payload) });
      else await api("/api/sandbox-providers", { method: "POST", body: JSON.stringify(payload) });
      toast(isCustom ? "Unverified sandbox provider saved" : "Sandbox provider saved");
      close();
      renderSandboxSettings(pane, $("settings-meta"));
    } catch (e) { err.textContent = e.message; }
  };
  const close = showEditorModal(
    v ? `Edit ${v.name}` : (isCustom ? "New custom sandbox provider" : "New sandbox provider"),
    body, save);
}

function collectSettings(fields, spec) {
  const out = {};
  for (const s of (spec ? spec.settings : [])) {
    const el = fields[s.key];
    if (!el) continue;
    if (s.row_field) continue;
    if (s.secret) {
      // a blank secret keeps the stored value (a masked {"len": n}), like the
      // model-provider form does; the placeholder already says so.
      out[s.key] = el.value ? el.value : (fields._storedSecret ? fields._storedSecret : "");
    } else if (s.kind === "bool") {
      out[s.key] = el.checked ? "1" : "0";
    } else {
      out[s.key] = el.value;
    }
  }
  return out;
}


async function renderProjectsSettings(pane, meta) {
  const [projects] = await Promise.all([loadProjects(), loadProviders(), loadSandboxProviders()]);
  meta.textContent = `${projects.length} project${projects.length === 1 ? "" : "s"}`;
  const list = h("div", { class: "card-body tight" });
  if (!projects.length) {
    list.appendChild(emptyCard("<strong>No projects yet.</strong><br>A project is a repo plus its env and default model — pick one when you start a thread.<br>Import repositories granted to the GitHub App, or add one by hand."));
  }
  for (const p of projects) {
    const envKeys = Object.keys(p.env || {});
    const provider = state.providers.find((v) => v.id === p.default_provider_id);
    const threads = state.threads.filter((t) => t.project_id === p.id && !t.archived_at).length;
    const actions = h("div", { class: "lr-actions" });
    const newBtn = h("button", { class: "btn btn-ghost btn-sm", type: "button", title: "New thread in this project", html: icon("plus") });
    newBtn.onclick = () => newThreadFlow(p.id);
    const editBtn = h("button", { class: "btn btn-ghost btn-sm", type: "button" }, "Edit");
    editBtn.onclick = () => openProjectEditor(pane, p);
    const delBtn = h("button", { class: "btn btn-ghost btn-sm btn-danger-ghost", type: "button", title: "Delete project", html: icon("trash") });
    delBtn.onclick = async () => {
      const ok = await showModal({ title: "Delete project", body: `Delete ${p.name}? This is refused while unarchived threads still use it.`, okText: "Delete", okClass: "danger" });
      if (!ok) return;
      try { await api(`/api/projects/${p.id}`, { method: "DELETE" }); await loadProjects(); renderProjectsSettings(pane, meta); refreshThreads(); }
      catch (e) { toast(e.message, "error"); }
    };
    actions.append(newBtn, editBtn, delBtn);
    const row = h("div", { class: "list-row" },
      h("div", { class: "lr-main" },
        h("div", { class: "lr-title" }, h("span", { class: "p-swatch", style: p.color ? `--project-color:${p.color}` : "" }),
          h("span", { text: p.name }),
          provider ? h("span", { class: "chip", text: provider.name }) : null,
          envKeys.length ? h("span", { class: "chip", text: `${envKeys.length} env` }) : null),
        h("div", { class: "lr-sub mono", text: `${p.repo_url.replace(/^https:\/\/github\.com\//, "")} · ${p.default_branch || "main"} · ${threads} thread${threads === 1 ? "" : "s"}` })),
      actions);
    list.appendChild(row);
  }
  const addBtn = h("button", { class: "btn btn-primary", type: "button", html: `${icon("plus")}<span>New project</span>` });
  addBtn.onclick = () => openProjectEditor(pane, null);
  const importBtn = h("button", { class: "btn btn-outline", type: "button", html: `${icon("github")}<span>From GitHub</span>` });
  importBtn.onclick = () => openGithubPicker(pane);
  paneInner(pane,
    pageHead("A project bundles a GitHub repo with its env, sandbox size and default model. Threads created in it clone the repo.", importBtn, addBtn),
    h("div", { class: "card" }, list));
}

async function openProjectEditor(pane, p) {
  // The sandbox catalog says which runtimes can size a sandbox per create;
  // fetched here so the form shows the size fields only where they apply.
  if (!state.sandboxCatalog) {
    state.sandboxCatalog = (await api("/api/sandbox-providers/catalog").catch(() => ({ kinds: [] }))).kinds || [];
  }
  const providers = state.providers;
  const sandboxProviders = state.sandboxProviders || [];
  const sbDefault = sandboxProviders.find((v) => v.is_default);
  const globalDefault = providers.find((v) => v.is_default);
  const f = {
    name: h("input", { class: "input", placeholder: "ankacloud", value: p ? p.name : "", autocomplete: "off" }),
    repo: h("input", { class: "input", placeholder: "https://github.com/<owner>/<repo>", value: p ? p.repo_url : "", autocomplete: "off" }),
    color: h("input", { class: "input color-input", type: "color", value: (p && p.color) || "" }),
    branch: h("input", { class: "input", placeholder: "main", value: p ? (p.default_branch || "main") : "", autocomplete: "off" }),
    template: h("input", { class: "input", placeholder: "global default (E2B_TEMPLATE)", value: p && p.template ? p.template : "", autocomplete: "off" }),
    // min/max are filled from the sandbox catalog below: only a provider that
    // declares a bound may narrow the field, and the rest keep "any positive".
    vcpu: h("input", { class: "input", type: "number", min: "1", placeholder: "template", value: p && p.vcpu != null ? p.vcpu : "" }),
    ram: h("input", { class: "input", type: "number", min: "1", placeholder: "template", value: p && p.ram_mb != null ? p.ram_mb : "" }),
    provider: h("select", { class: "input" }, [
      h("option", { value: "", text: `Global default${globalDefault ? ` (${globalDefault.name})` : ""}` }),
      ...providers.map((v) => {
        const ms = v.models || [];
        const dm = ms.find((m) => m.is_default) || ms[0];
        return h("option", { value: v.id, text: dm ? `${v.name} · ${dm.model}` : v.name, selected: p && p.default_provider_id === v.id });
      }),
    ]),
    sandboxProvider: h("select", { class: "input" }, [
      h("option", { value: "", text: `Global default${sbDefault ? ` (${sbDefault.name})` : ""}` }),
      ...sandboxProviders.map((v) => h("option", { value: v.id, text: v.name, selected: p && p.sandbox_provider_id === v.id })),
    ]),
    // env values are masked server-side and PUT replaces env wholesale: show
    // keys only, never pretend to show the values.
    env: h("textarea", { class: "input env-editor", rows: "5", spellcheck: "false",
      placeholder: "KEY=VALUE, one per line\nOR_MODEL=openai/gpt-4o\n(GITHUB_TOKEN belongs in the control-plane env)" }),
  };
  f.env.value = p && p.env ? Object.keys(p.env).map((k) => `${k}=`).join("\n") : "";
  const err = h("div", { class: "inline-error" });
  const field = (label, ...nodes) => h("div", { class: "field" }, h("label", { text: label }), ...nodes);

  // Machine size is a create-time choice only where the provider has the
  // ``sizing`` capability (Luxor, Runta, InstaBox, Tensorlake, Docker). E2B, GMI and Sandcovery fix
  // it when the template is built, so there it is shown read-only instead of
  // being editable.
  const runtimeSpec = (kind) => (state.sandboxCatalog || []).find((k) => k.kind === kind);
  const sizedRuntime = (id) => {
    const chosen = id ? sandboxProviders.find((v) => v.id === id) : sbDefault;
    const spec = chosen ? runtimeSpec(chosen.base_kind || chosen.kind) : runtimeSpec("e2b");
    return !!(spec && (spec.capabilities || []).includes("sizing"));
  };
  // The provider's declared bound for a project size field (MB for ram_mb),
  // or null where it declares none — then the field keeps its loose minimum.
  const sizeBound = (id, field) => {
    const chosen = id ? sandboxProviders.find((v) => v.id === id) : sbDefault;
    const spec = chosen ? runtimeSpec(chosen.base_kind || chosen.kind) : runtimeSpec("e2b");
    return ((spec && spec.size_bounds) || {})[field] || null;
  };
  const sizeHelp = h("div", { class: "help" });
  const sizeRow = h("div", { class: "grid-2" },
    field("vCPU", f.vcpu, sizeHelp), field("RAM MB", f.ram));
  const syncSizeRow = () => {
    const sized = sizedRuntime(f.sandboxProvider.value);
    sizeRow.hidden = !sized;
    // Only a sizing runtime reads these; for E2B the row is hidden, so its
    // placeholders must not suggest the template's size can be overridden.
    const ram = sized ? sizeBound(f.sandboxProvider.value, "ram_mb") : null;
    const range = ram ? `${ram.min}–${ram.max}` : "";
    f.vcpu.placeholder = sized ? "provider default" : "template";
    f.ram.placeholder = sized ? (ram ? range : "provider default") : "template";
    f.ram.min = ram ? String(ram.min) : "1";
    f.ram.max = ram ? String(ram.max) : "";
    sizeHelp.textContent = sized
      ? "Applied when the sandbox is created (this provider can size per thread)."
        + (ram ? ` RAM is in MB and must be ${range}; the provider rejects anything outside, so 2 GB is 2048.` : "")
      : "";
  };
  f.sandboxProvider.addEventListener("change", syncSizeRow);
  syncSizeRow();

  // The sidebar identifies a project by its color. Leaving the swatch alone on
  // a new project stores its initial color; editing a project that has none
  // adds one only if the swatch is used.
  let colorPicked = !!(p && p.color);
  f.color.addEventListener("input", () => { colorPicked = true; });

  const form = h("div", { class: "editor-form" },
    h("div", { class: "grid-2" }, field("Name", f.name), field("Default branch", f.branch)),
    field("Repository", f.repo),
    field("Sidebar color", h("div", { class: "color-row" }, f.color),
      h("div", { class: "help", text: "Tints this project's group and every thread in it, so a thread's project is readable at a glance." })),
    h("div", { class: "grid-2" }, field("Sandbox template", f.template), field("Default model provider", f.provider)),
    field("Sandbox runtime", f.sandboxProvider, h("div", { class: "help", text: "Which sandbox runtime runs this project's threads; empty uses the global default or the control-plane env's E2B settings." })),
    sizeRow,
    field("Environment", f.env, h("div", { class: "help", text: p
      ? "Saving replaces env wholesale and existing values are not shown — re-enter the values you keep."
      : "One KEY=VALUE per line. Values are stored whole and never echoed back." })),
    err);

  const save = h("button", { class: "btn btn-primary", type: "button", text: p ? "Save project" : "Create project" });
  save.onclick = async () => {
    err.textContent = "";
    const num = (el, label) => {
      const raw = el.value.trim();
      if (!raw) return null;
      const n = Number(raw);
      if (!Number.isInteger(n) || n <= 0) throw new Error(`${label} must be a positive integer`);
      return n;
    };
    try {
      const body = {
        name: f.name.value.trim(),
        repo_url: f.repo.value.trim(),
        default_branch: f.branch.value.trim() || "main",
        template: f.template.value.trim() || null,
        // Keep a size the runtime cannot apply out of the row entirely: it
        // would read as a setting that does something.
        vcpu: sizedRuntime(f.sandboxProvider.value) ? num(f.vcpu, "vCPU") : null,
        ram_mb: sizedRuntime(f.sandboxProvider.value) ? num(f.ram, "RAM (MB)") : null,
        env: parseEnvText(f.env.value),
        color: colorPicked ? f.color.value : null,
        default_provider_id: f.provider.value || null,
        sandbox_provider_id: f.sandboxProvider.value || null,
      };
      if (!body.name) throw new Error("Name is required");
      if (!/^https:\/\/github\.com\/[\w.-]+\/[\w.-]+?(\.git)?$/.test(body.repo_url))
        throw new Error("Repository must be https://github.com/<owner>/<repo>");
      if (p) await api(`/api/projects/${p.id}`, { method: "PUT", body: JSON.stringify(body) });
      else await api("/api/projects", { method: "POST", body: JSON.stringify(body) });
      toast(p ? "Project saved" : `Project ${body.name} created`);
      await loadProjects();
      renderProjectsSettings(pane, $("settings-meta"));
      refreshThreads();
    } catch (e) { err.textContent = e.message; }
  };

  showEditorModal(p ? `Edit ${p.name}` : "New project", form, save, { wide: true });
}

async function openGithubPicker(pane) {
  const body = h("div", { class: "editor-form" });
  const close = showDialog("Import from GitHub", body, []);
  body.innerHTML = `<div class="hint">Loading repositories…</div>`;

  let data;
  try { data = await api("/api/github/repos"); }
  catch (e) {
    body.innerHTML = "";
    body.appendChild(h("div", { class: "notice notice-warn", html: `${icon("alert")}<div>${escapeHtml(e.message)}.<br>` +
      `Connect GitHub in the sidebar, or set GITHUB_APP_ID / GITHUB_APP_PRIVATE_KEY on the control plane.</div>` }));
    return;
  }
  body.innerHTML = "";
  const links = [];
  if (data.install_url) links.push(`<a href="${escapeHtml(data.install_url)}" target="_blank" rel="noopener">Install the App</a>`);
  for (const u of data.manage_urls || []) links.push(`<a href="${escapeHtml(u)}" target="_blank" rel="noopener">Grant more repositories</a>`);
  if (links.length) body.appendChild(h("div", { class: "hint", html: links.join(" · ") + "<br>Repos ticked on GitHub become reachable after reopening this dialog." }));
  if (!data.repos.length) { body.appendChild(h("div", { class: "hint", text: "The App installation has no repositories granted yet." })); return; }
  const boxes = [];
  const list = h("div", { class: "modal-extra", style: "max-height:44vh" });
  for (const r of data.repos) {
    const has = !!r.project_id;
    const cb = h("input", { type: "checkbox", value: r.full_name, disabled: has, checked: has });
    cb.onchange = () => { add.disabled = !boxes.some((b) => b.checked && !b.disabled); };
    boxes.push(cb);
    list.appendChild(h("label", {},
      cb,
      h("span", { text: r.full_name }),
      has ? h("span", { class: "chip chip-accent", text: "project" }) : null,
      h("span", { class: "desc", text: `${r.default_branch}${r.private ? " · private" : ""}` })));
  }
  body.appendChild(list);
  const add = h("button", { class: "btn btn-primary", type: "button", text: "Add selected", disabled: true });
  add.onclick = async () => {
    const names = boxes.filter((b) => b.checked && !b.disabled).map((b) => b.value);
    if (!names.length) return;
    try {
      const res = await api("/api/github/import-repos", { method: "POST", body: JSON.stringify({ repos: names }) });
      const parts = [`${res.created.length} added`];
      if (res.skipped.length) parts.push(`${res.skipped.length} existed`);
      if (res.missing.length) parts.push(`unreachable: ${res.missing.join(", ")}`);
      toast(parts.join(" · "));
      close();
      await loadProjects();
      renderProjectsSettings(pane, $("settings-meta"));
      refreshThreads();
    } catch (e) { toast(e.message, "error"); }
  };
  dialogActions().append(add);
}

/* ---------------- Model providers ---------------- */
const PROBE_TYPES = new Set(["openai", "openai_responses", "gmi"]);

async function renderProvidersSettings(pane, meta) {
  const providers = await loadProviders();
  meta.textContent = `${providers.length} provider${providers.length === 1 ? "" : "s"}`;
  const list = h("div", { class: "card-body tight" });
  if (!providers.length) {
    list.appendChild(emptyCard("<strong>No providers yet.</strong><br>Sandboxes fall back to the LLM settings in the control-plane env.<br>Add a provider to pick models per project, or to make it the global default."));
  }
  for (const v of providers) {
    const actions = h("div", { class: "lr-actions" });
    if (!v.is_default) {
      const def = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Make default" });
      def.onclick = async () => {
        try { await api(`/api/providers/${v.id}`, { method: "PUT", body: JSON.stringify({ is_default: true }) }); }
        catch (e) { toast(e.message, "error"); }
        renderProvidersSettings(pane, meta);
      };
      actions.appendChild(def);
    }
    const edit = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Edit" });
    edit.onclick = () => openProviderEditor(pane, v);
    const del = h("button", { class: "btn btn-ghost btn-sm btn-danger-ghost", type: "button", title: "Delete", html: icon("trash") });
    del.onclick = async () => {
      const ok = await showModal({ title: "Delete provider", body: `Delete ${v.name}? Refused while a project uses it as its default.`, okText: "Delete", okClass: "danger" });
      if (!ok) return;
      try { await api(`/api/providers/${v.id}`, { method: "DELETE" }); renderProvidersSettings(pane, meta); }
      catch (e) { toast(e.message, "error"); }
    };
    actions.append(edit, del);
    list.appendChild(h("div", { class: "list-row" },
      h("div", { class: "lr-main" },
        h("div", { class: "lr-title" }, h("span", { text: v.name }),
          v.is_default ? h("span", { class: "chip chip-accent", text: "default" }) : null),
        h("div", { class: "lr-sub mono", text: `${v.api_type}${v.base_url ? " · " + v.base_url : ""}` }),
        h("div", { class: "lr-sub mono", text: (v.models || [])
          .map((m) => m.model + (m.is_default ? "  ✓default" : "")).join(" · ") || "no models" }),
        h("div", { class: "lr-sub", text: `key ${v.api_key && v.api_key.len ? `stored (${v.api_key.len} chars)` : "not set"}` })),
      actions));
  }
  const addBtn = h("button", { class: "btn btn-primary", type: "button", html: `${icon("plus")}<span>New provider</span>` });
  addBtn.onclick = () => openProviderEditor(pane, null);
  paneInner(pane,
    pageHead("OpenAI-compatible or native endpoints used by the agents inside sandboxes. The global default applies to projects without their own.", addBtn),
    h("div", { class: "card" }, list));
}

function openProviderEditor(pane, v) {
  const EFFORTS = [["", "env default"], ["none", "none"], ["minimal", "minimal"], ["low", "low"],
                   ["medium", "medium"], ["high", "high"], ["xhigh", "xhigh"], ["max", "max"], ["auto", "auto"]];
  const f = {
    name: h("input", { class: "input", placeholder: "openrouter", value: v ? v.name : "", autocomplete: "off" }),
    type: h("select", { class: "input" }, ["openai", "openai_responses", "anthropic", "gemini"].map((t) => h("option", { value: t, text: t, selected: (v ? v.api_type : "openai") === t }))),
    base: h("input", { class: "input", placeholder: "https://openrouter.ai/api/v1", value: v ? v.base_url || "" : "", autocomplete: "off" }),
    key: h("input", { class: "input", type: "password", autocomplete: "new-password",
      placeholder: v && v.api_key && v.api_key.len ? `API key stored (${v.api_key.len} chars) — leave blank to keep` : "API key" }),
    def: h("input", { type: "checkbox", checked: v ? !!v.is_default : !state.providers.length }),
  };
  const dl = h("datalist", { id: "vf-models" });
  const hint = h("div", { class: "help" });
  const err = h("div", { class: "inline-error" });
  const rows = h("div", { class: "modal-extra" });      // enabled-model rows
  const probed = h("div", { class: "modal-extra" });    // gateway models to tick on
  const modelRows = [];

  // One enabled model: the default radio + limits. Limits travel with the
  // model everywhere (config.toml's model_config), so a custom model name is
  // never sized by ankaloop's heuristics.
  const addModelRow = (m = {}) => {
    const row = {
      id: m.id || null,
      radio: h("input", { type: "radio", name: "pv-default-model", title: "Default model" }),
      model: h("input", { class: "input grow", list: "vf-models", placeholder: "openai/gpt-4o", value: m.model || "", autocomplete: "off" }),
      ctx: h("input", { class: "input num", type: "number", min: "1", placeholder: "context", value: m.context_window || "" }),
      out: h("input", { class: "input num", type: "number", min: "1", placeholder: "max out", value: m.output_limit || "" }),
      effort: h("select", { class: "input" }, EFFORTS.map(([value, label]) => h("option", { value, text: label, selected: (m.reasoning_effort || "") === value }))),
      vision: h("select", { class: "input", title: "Image input capability" },
        [["", "images: auto"], ["1", "images: yes"], ["0", "images: no"]].map(([value, label]) =>
          h("option", { value, text: label,
                        selected: (m.supports_images === true ? "1" : m.supports_images === false ? "0" : "") === value }))),
    };
    const rm = h("button", { class: "btn btn-ghost btn-sm", type: "button", title: "Remove model", html: icon("trash") });
    rm.onclick = () => {
      const i = modelRows.indexOf(row);
      if (i >= 0) modelRows.splice(i, 1);
      row.el.remove();
    };
    row.el = h("div", { class: "model-row" }, row.radio, row.model, row.ctx, row.out, row.effort, row.vision, rm);
    modelRows.push(row);
    rows.appendChild(row.el);
    return row;
  };

  const renderProbed = (models) => {
    probed.innerHTML = "";
    if (!models.length) return;
    probed.appendChild(h("div", { class: "extra-label", text: "Enable models from the gateway:" }));
    for (const m of models) {
      const cb = h("input", { type: "checkbox", value: m.id });
      cb.onchange = () => {
        const existing = modelRows.find((r) => r.model.value === m.id);
        if (cb.checked && !existing) addModelRow({ model: m.id, context_window: m.context_window, output_limit: m.output_limit });
        if (!cb.checked && existing) existing.el.querySelector('[title="Remove model"]').click();
      };
      probed.appendChild(h("label", {},
        cb,
        h("span", { text: m.id }),
        h("span", { class: "desc", text: [m.context_window ? `${m.context_window} ctx` : "", m.output_limit ? `${m.output_limit} out` : ""].filter(Boolean).join(" · ") })));
    }
  };

  const probe = h("button", { class: "btn btn-outline btn-sm", type: "button", html: `${icon("cube")}<span>Fetch models</span>` });
  const syncHint = () => {
    const can = PROBE_TYPES.has(f.type.value);
    probe.disabled = !can;
    hint.textContent = can
      ? "Fetch models lists {base_url}/models through the control plane and fills context / output limits when reported. Tick the models to enable; the radio picks the default."
      : `api_type ${f.type.value} has no OpenAI-compatible /models endpoint — add the models and limits by hand.`;
  };
  f.type.onchange = syncHint;
  probe.onclick = async () => {
    const body = { api_type: f.type.value, base_url: f.base.value.trim() };
    if (f.key.value) body.api_key = f.key.value;
    const path = v ? `/api/providers/${v.id}/probe-models` : "/api/providers/probe-models";
    probe.disabled = true;
    try {
      const res = await api(path, { method: "POST", body: JSON.stringify(body) });
      const models = res.models || [];
      dl.innerHTML = models.map((m) => `<option value="${escapeHtml(m.id)}"${m.context_window ? ` label="${m.context_window} ctx"` : ""}></option>`).join("");
      renderProbed(models);
      toast(`${models.length} models — tick the ones to enable`);
    } catch (e) { toast(e.message, "error"); }
    finally { probe.disabled = false; syncHint(); }
  };
  syncHint();

  for (const m of (v && v.models) || []) addModelRow(m);
  if (!modelRows.length) addModelRow();

  const addModel = h("button", { class: "btn btn-outline btn-sm", type: "button", html: `${icon("plus")}<span>Add model</span>` });
  addModel.onclick = () => addModelRow().model.focus();

  const field = (label, ...nodes) => h("div", { class: "field" }, h("label", { text: label }), ...nodes);
  const form = h("div", { class: "editor-form" },
    h("div", { class: "grid-2" }, field("Name", f.name), field("API type", f.type)),
    field("Base URL", f.base),
    field("API key", f.key),
    field("Models — the radio marks the default new threads get", rows,
      h("div", { class: "row" }, addModel, probe), dl, probed),
    h("label", { class: "check" }, f.def, h("span", { text: "Global default for projects without their own provider" })),
    hint, err);

  const save = h("button", { class: "btn btn-primary", type: "button", text: v ? "Save provider" : "Create provider" });
  save.onclick = async () => {
    err.textContent = "";
    const models = modelRows.map((r) => ({
      ...(r.id ? { id: r.id } : {}),
      model: r.model.value.trim(),
      context_window: r.ctx.value ? Number(r.ctx.value) : null,
      output_limit: r.out.value ? Number(r.out.value) : null,
      reasoning_effort: r.effort.value || null,
      supports_images: r.vision.value === "" ? null : r.vision.value === "1",
      is_default: r.radio.checked,
    }));
    const body = {
      name: f.name.value.trim(),
      api_type: f.type.value,
      base_url: f.base.value.trim(),
      is_default: f.def.checked,
      models,
    };
    if (f.key.value || !v) body.api_key = f.key.value;
    try {
      if (!body.name) throw new Error("Name is required");
      if (!models.length || models.some((m) => !m.model)) throw new Error("Every enabled model needs a name");
      if (v) await api(`/api/providers/${v.id}`, { method: "PUT", body: JSON.stringify(body) });
      else await api("/api/providers", { method: "POST", body: JSON.stringify(body) });
      closeEditor();
      toast("Provider saved");
      renderProvidersSettings(pane, $("settings-meta"));
    } catch (e) { err.textContent = e.message; }
  };
  const closeEditor = showEditorModal(v ? `Edit ${v.name}` : "New provider", form, save);
}

/* Dialogs are built into #modal-overlay with the app's own primitives, so the
 * settings panes keep one visual language for every form. */
let dialogCleanup = null;
// The overlay's original showModal() nodes, captured at load. An editor dialog
// replaces the overlay's children and showModal() later fills in
// #modal-title/#modal-body/#modal-extra/#modal-ok, so closing one must put the
// original set back or every later dialog (rename, archive, a thread's MCP
// servers) throws on a missing id.
let dialogHome = null;

function showDialog(title, body, buttons, { wide = false } = {}) {
  const ov = $("modal-overlay");
  ov.replaceChildren(...dialogHome);
  dialogCleanup = null;  // the previous dialog's nodes went with its close()
  // Detach, not discard: the modal reuses #modal-body and #modal-actions, and
  // showModal() needs the rest back once this dialog closes.
  const home = [...ov.children];
  ov.replaceChildren();
  const actions = h("div", { class: "modal-actions" });
  const modal = h("div", { class: "modal" + (wide ? " modal-wide" : ""), role: "dialog", "aria-modal": "true" },
    h("div", { class: "modal-head" }, h("h2", { text: title })),
    h("div", { class: "modal-body" }, body),
    actions);
  ov.appendChild(modal);
  ov.hidden = false;
  const close = () => {
    document.removeEventListener("keydown", onKey, true);
    ov.hidden = true;
    ov.replaceChildren(...home);
    dialogCleanup = null;
  };
  const onKey = (e) => { if (e.key === "Escape") { e.stopPropagation(); e.preventDefault(); close(); } };
  document.addEventListener("keydown", onKey, true);
  ov.onclick = (e) => { if (e.target === ov) close(); };
  const cancel = h("button", { class: "btn btn-ghost", type: "button", text: "Cancel" });
  cancel.onclick = close;
  actions.append(cancel, ...buttons);
  dialogCleanup = close;
  const first = body.querySelector("input, select, textarea");
  if (first) setTimeout(() => first.focus(), 0);
  return close;
}

function dialogActions() { return $("modal-overlay").querySelector(".modal-actions"); }

function showEditorModal(title, form, primary, opts = {}) {
  return showDialog(title, form, [primary], opts);
}

/* ---------------- Skills ---------------- */
async function renderSkillsSettings(pane, meta) {
  const skills = await loadSkills();
  meta.textContent = `${skills.length} skill${skills.length === 1 ? "" : "s"}`;
  const list = h("div", { class: "card-body tight" });
  if (!skills.length) {
    list.appendChild(emptyCard("<strong>No skills yet.</strong><br>A skill is a folder with a <code>SKILL.md</code> (name + description in YAML frontmatter). New sandboxes get the skills their thread mounts."));
  }
  for (const sk of skills) {
    const actions = h("div", { class: "lr-actions" });
    const edit = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Edit" });
    edit.onclick = () => openSkillEditor(pane, sk);
    const del = h("button", { class: "btn btn-ghost btn-sm btn-danger-ghost", type: "button", title: "Delete", html: icon("trash") });
    del.onclick = async () => {
      const ok = await showModal({
        title: "Delete skill",
        body: `Delete “${sk.name}”? Sandboxes created before now keep their copy; new threads no longer get it.`,
        okText: "Delete", okClass: "danger",
      });
      if (!ok) return;
      try { await api(`/api/skills/${encodeURIComponent(sk.name)}`, { method: "DELETE" }); renderSkillsSettings(pane, meta); refreshThreads(); }
      catch (e) { toast(e.message, "error"); }
    };
    actions.append(edit, del);
    list.appendChild(h("div", { class: "list-row" },
      h("div", { class: "lr-main" },
        h("div", { class: "lr-title" }, h("span", { text: sk.name }), sk.error ? h("span", { class: "chip chip-danger", text: "invalid" }) : null),
        h("div", { class: "lr-sub", text: sk.error || sk.description || "" }),
        (sk.files || []).length > 1 ? h("div", { class: "lr-sub mono", text: sk.files.join(", ") }) : null),
      actions));
  }
  const bm = state.bindingMode;
  const modeHint = bm
    ? (bm.default_bind
        ? `Threads without a binding mount every skill (${bm.available.length} ≤ ${bm.default_bind_max}). Bind one to mount only its picks.`
        : `Threads without a binding mount no skill (${bm.available.length} > ${bm.default_bind_max}). Pick the skills each thread may use — ticking is a filter, not a priority.`)
    : "";
  const addBtn = h("button", { class: "btn btn-primary", type: "button", html: `${icon("plus")}<span>New skill</span>` });
  addBtn.onclick = () => openSkillEditor(pane, null);
  paneInner(pane,
    pageHead("Reusable instructions the agent can load. Skills live as files in the config dir; each new sandbox receives the set its thread mounts.", addBtn),
    h("div", { class: "card" },
      h("div", { class: "card-head" }, h("h3", { text: "Catalog" }), modeHint ? h("span", { class: "sub", text: modeHint }) : null),
      list));
}

async function openSkillEditor(pane, sk) {
  const name = h("input", { class: "input", placeholder: "release-notes", value: sk ? sk.name : "", disabled: !!sk, autocomplete: "off" });
  const files = h("textarea", { class: "input doc-editor", spellcheck: "false" });
  const err = h("div", { class: "inline-error" });
  if (sk) {
    try { files.value = (await api(`/api/skills/${encodeURIComponent(sk.name)}/body`)).body || ""; }
    catch (e) { toast(e.message, "error"); }
  } else {
    files.value = "---\nname: my-skill\ndescription: What this skill does and the situations that should trigger it.\n---\n\n# My Skill\n\nSteps…\n";
  }
  const form = h("div", { class: "editor-form" },
    h("div", { class: "field" }, h("label", { text: "Name" }), name),
    h("div", { class: "field" }, h("label", { text: "SKILL.md" }), files,
      h("div", { class: "help", text: "Written to skills/<name>/SKILL.md. The YAML frontmatter needs name and description." })),
    err);
  const save = h("button", { class: "btn btn-primary", type: "button", text: "Save skill" });
  const close = showEditorModal(sk ? `Edit ${sk.name}` : "New skill", form, save, { wide: true });
  save.onclick = async () => {
    err.textContent = "";
    try {
      const n = name.value.trim();
      if (!n) throw new Error("Name is required");
      await api(`/api/skills/${encodeURIComponent(n)}`, {
        method: "PUT",
        body: JSON.stringify({ files: { "SKILL.md": files.value }, overwrite: true }),
      });
      toast(`Skill ${n} saved — new sandboxes pick it up`);
      close();
      renderSkillsSettings(pane, $("settings-meta"));
      refreshThreads();
    } catch (e) { err.textContent = e.message; }
  };
  (sk ? files : name).focus();
}

/* ---------------- MCP servers ---------------- */
/* One row per server; the sandbox's ankaloop connects to it (stdio: it runs
 * the command inside the sandbox; http: it calls the Streamable HTTP URL).
 * The control plane only renders them into each sandbox's config.toml. */
async function renderMcpSettings(pane, meta) {
  const servers = await loadMcpServers();
  const enabled = servers.filter((s) => s.enabled).length;
  meta.textContent = `${enabled}/${servers.length} enabled`;
  const list = h("div", { class: "card-body tight" });
  if (!servers.length) {
    list.appendChild(emptyCard("<strong>No MCP servers yet.</strong><br>Add one to give the agents tools from an MCP server. Servers are written into each sandbox's <code>config.toml</code>; a thread uses every enabled server unless you pick a subset from its ⋯ menu."));
  }
  for (const sv of servers) {
    const actions = h("div", { class: "lr-actions" });
    const toggle = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: sv.enabled ? "Disable" : "Enable" });
    toggle.onclick = async () => {
      try { await api(`/api/mcp/servers/${sv.id}`, { method: "PUT", body: JSON.stringify({ enabled: !sv.enabled }) }); renderMcpSettings(pane, meta); }
      catch (e) { toast(e.message, "error"); }
    };
    const check = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Check" });
    check.onclick = async () => {
      check.disabled = true;
      try {
        const res = await api(`/api/mcp/servers/${sv.id}/probe`, { method: "POST", body: "{}" });
        if (res.ok === null) toast(res.detail);
        else toast(`${res.tools.length} tool${res.tools.length === 1 ? "" : "s"}: ${res.tools.map((x) => x.name).join(", ") || "(none)"}`);
      } catch (e) { toast(e.message, "error"); }
      finally { check.disabled = false; }
    };
    const edit = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Edit" });
    edit.onclick = () => openMcpEditor(pane, sv);
    const del = h("button", { class: "btn btn-ghost btn-sm btn-danger-ghost", type: "button", title: "Delete", html: icon("trash") });
    del.onclick = async () => {
      const ok = await showModal({ title: "Delete MCP server", body: `Delete “${sv.name}”? Threads keep the name in their binding, but it stops being offered.`, okText: "Delete", okClass: "danger" });
      if (!ok) return;
      try { await api(`/api/mcp/servers/${sv.id}`, { method: "DELETE" }); renderMcpSettings(pane, meta); }
      catch (e) { toast(e.message, "error"); }
    };
    actions.append(check, toggle, edit, del);
    const secrets = [...Object.keys(sv.env || {}), ...Object.keys(sv.headers || {})];
    const users = [sv.enabled ? "sandboxes" : null, sv.home_agent ? HOME_NAME : null].filter(Boolean);
    list.appendChild(h("div", { class: "list-row mcp-row" },
      h("div", { class: "lr-main" },
        h("div", { class: "lr-title" }, h("span", { text: sv.name }),
          h("span", { class: "chip", text: sv.transport }),
          sv.enabled ? null : h("span", { class: "chip", text: "disabled" })),
        // The target is the one thing worth reading in full, so it wraps
        // instead of being cut to "https://mcp.l…" on a phone.
        h("div", { class: "lr-sub mono", text: sv.transport === "http" ? sv.url || "" : [sv.command, ...(sv.args || [])].join(" ") }),
        h("div", { class: "lr-sub", text: (users.length ? "available to " + users.join(" and ") : "disabled") +
          (secrets.length ? ` · secrets: ${secrets.join(", ")}` : "") }),
        ),
      actions));
  }
  const addBtn = h("button", { class: "btn btn-primary", type: "button", html: `${icon("plus")}<span>New MCP server</span>` });
  addBtn.onclick = () => openMcpEditor(pane, null);
  paneInner(pane,
    pageHead(`Tools agents get from MCP servers. Threads receive them through their sandbox's ankaloop config.toml (rendered when the sandbox is created); ${HOME_NAME} can call http servers enabled for it. Secrets never leave the control plane unrendered.`, addBtn),
    h("div", { class: "card" }, list));
}

/* "KEY=value" lines <-> object, for env vars and headers. */
function parsePairs(text) {
  const out = {};
  for (const line of String(text || "").split("\n")) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const i = trimmed.indexOf("=");
    if (i < 1) throw new Error(`Expected NAME=value, got “${trimmed}”`);
    out[trimmed.slice(0, i).trim()] = trimmed.slice(i + 1).trim();
  }
  return out;
}

function openMcpEditor(pane, sv) {
  const f = {
    name: h("input", { class: "input", placeholder: "linear", value: sv ? sv.name : "", autocomplete: "off" }),
    transport: h("select", { class: "input input-select" }, ["stdio", "http"].map((t) =>
      h("option", { value: t, text: t, selected: (sv ? sv.transport : "http") === t }))),
    command: h("input", { class: "input", placeholder: "npx", value: sv ? sv.command || "" : "", autocomplete: "off" }),
    args: h("textarea", { class: "input", rows: "3", placeholder: "one argument per line", spellcheck: "false" }),
    url: h("input", { class: "input", placeholder: "https://mcp.linear.app/mcp", value: sv ? sv.url || "" : "", autocomplete: "off" }),
    env: h("textarea", { class: "input", rows: "3", placeholder: "API_KEY=… (one per line)", spellcheck: "false" }),
    headers: h("textarea", { class: "input", rows: "3", placeholder: "Authorization=Bearer … (one per line)", spellcheck: "false" }),
  };
  f.args.value = sv ? (sv.args || []).join("\n") : "";
  // Enable/disable lives here as well as in the row: the row button is a
  // shortcut, this is where the server's whole state is decided.
  f.enabled = h("input", { type: "checkbox", checked: sv ? !!sv.enabled : true });
  f.home = h("input", { type: "checkbox", checked: sv ? !!sv.home_agent : false });
  // Masked values come back as {len}: show a placeholder instead of the secret.
  const pairLines = (obj) => Object.entries(obj || {}).map(([k, v]) => `${k}=${v && typeof v === "object" ? "" : v}`).join("\n");
  f.env.value = sv ? pairLines(sv.env) : "";
  f.headers.value = sv ? pairLines(sv.headers) : "";
  const hint = h("div", { class: "help" });
  const err = h("div", { class: "inline-error" });
  const stdioFields = h("div", { class: "editor-form" },
    h("div", { class: "field" }, h("label", { text: "Command" }), f.command),
    h("div", { class: "field" }, h("label", { text: "Arguments" }), f.args),
    h("div", { class: "field" }, h("label", { text: "Environment" }), f.env));
  const httpFields = h("div", { class: "editor-form" },
    h("div", { class: "field" }, h("label", { text: "URL" }), f.url),
    h("div", { class: "field" }, h("label", { text: "Headers" }), f.headers));
  const homeField = h("label", { class: "check" }, f.home,
    h("span", { text: `Let ${HOME_NAME} use this server` }));
  const homeHint = h("div", { class: "help" });
  const sync = () => {
    const isStdio = f.transport.value === "stdio";
    stdioFields.hidden = !isStdio;
    httpFields.hidden = isStdio;
    hint.textContent = isStdio
      ? "The command runs inside each sandbox, so it must exist in the sandbox image (npx, uvx, python…)."
      : "The sandbox calls this URL with the headers. Leave a secret blank to keep the stored value.";
    // Only remote servers can be offered to the home agent: a stdio command
    // would run on the control plane host, outside the sandbox.
    f.home.disabled = isStdio;
    if (isStdio) f.home.checked = false;
    homeField.hidden = isStdio;
    homeHint.textContent = `${HOME_NAME} only uses http servers: a stdio command would run on the control plane host, outside any sandbox.`;
  };
  f.transport.onchange = sync;
  sync();
  const form = h("div", { class: "editor-form" },
    h("div", { class: "grid-2" }, h("div", { class: "field" }, h("label", { text: "Name" }), f.name),
      h("div", { class: "field" }, h("label", { text: "Transport" }), f.transport)),
    h("label", { class: "check" }, f.enabled, h("span", { text: "Enabled — threads created from now on get this server" })),
    stdioFields, httpFields, hint, homeField, homeHint, err);

  const save = h("button", { class: "btn btn-primary", type: "button", text: sv ? "Save server" : "Create server" });
  const close = showEditorModal(sv ? `Edit ${sv.name}` : "New MCP server", form, save);
  save.onclick = async () => {
    err.textContent = "";
    const transport = f.transport.value;
    const body = { name: f.name.value.trim(), transport, enabled: f.enabled.checked,
                   home_agent: !f.home.disabled && f.home.checked };
    try {
      if (!body.name) throw new Error("Name is required");
      if (transport === "stdio") {
        body.command = f.command.value.trim();
        body.args = f.args.value.split("\n").map((x) => x.trim()).filter(Boolean);
        body.env = parsePairs(f.env.value);
      } else {
        body.url = f.url.value.trim();
        body.headers = parsePairs(f.headers.value);
      }
      if (sv) await api(`/api/mcp/servers/${sv.id}`, { method: "PUT", body: JSON.stringify(body) });
      else await api("/api/mcp/servers", { method: "POST", body: JSON.stringify(body) });
      toast(`MCP server saved — applies to new sandboxes and ${HOME_NAME}'s next turn`);
      close();
      renderMcpSettings(pane, $("settings-meta"));
    } catch (e) { err.textContent = e.message; }
  };
  f.name.focus();
}

/* ---------------- Telegram ---------------- */
/* The bot token and whitelist live in the control plane's SQLite (env vars
 * are the fallback). Saving reloads the channel in place: only a new token
 * restarts the bot, so a running turn is never dropped. */
async function renderTelegramSettings(pane, meta) {
  const st = await api("/api/settings/telegram");
  const status = st.status || {};
  const running = status.running && status.enabled;
  meta.textContent = running ? `@${status.username || "bot"} · running` : (status.enabled ? "configured" : "not configured");

  const tokenHint = st.bot_token
    ? `A token is configured (${st.bot_token.len} characters, from ${st.bot_token_source === "db" ? "the control plane" : "the environment"}). Leave blank to keep it.`
    : "No token yet — the channel stays off. Create one with @BotFather (/newbot).";
  const token = h("input", { class: "input", type: "password", placeholder: st.bot_token ? "••••••••  (leave blank to keep)" : "123456:AA…", autocomplete: "off", spellcheck: "false" });
  const ids = h("input", { class: "input", value: (st.allowed_user_ids || []).join(", "), placeholder: "Your Telegram user id", autocomplete: "off", spellcheck: "false" });
  const err = h("div", { class: "inline-error" });
  const result = h("div", { class: "hint" });

  const check = h("button", { class: "btn btn-ghost", type: "button", text: "Check token" });
  check.onclick = async () => {
    check.disabled = true;
    result.textContent = "";
    try {
      const res = await api("/api/settings/telegram/check", { method: "POST", body: JSON.stringify({ bot_token: token.value.trim() || undefined }) });
      if (res.ok) { result.textContent = `Token is valid: @${res.username}`; toast(`@${res.username} is reachable`); }
      else { result.textContent = `Token check failed: ${res.error}`; toast("Token check failed", "error"); }
    } catch (e) { result.textContent = e.message; }
    finally { check.disabled = false; }
  };

  const save = h("button", { class: "btn btn-primary", type: "button", text: "Save" });
  save.onclick = async () => {
    err.textContent = "";
    const body = {};
    if (token.value.trim()) body.bot_token = token.value.trim();
    body.allowed_user_ids = ids.value.split(",").map((x) => x.trim()).filter(Boolean).map(Number);
    try {
      await api("/api/settings/telegram", { method: "PUT", body: JSON.stringify(body) });
      toast("Telegram settings saved");
      renderTelegramSettings(pane, meta);
    } catch (e) { err.textContent = e.message; }
  };
  const clear = h("button", { class: "btn btn-ghost btn-danger-ghost", type: "button", text: "Remove stored token" });
  clear.onclick = async () => {
    const ok = await showModal({ title: "Remove the Telegram bot", body: "Stop the bot and forget the token stored in the control plane? An environment token (TELEGRAM_BOT_TOKEN), if any, takes over again.", okText: "Remove", okClass: "danger" });
    if (!ok) return;
    try {
      await api("/api/settings/telegram", { method: "PUT", body: JSON.stringify({ bot_token: null }) });
      toast("Token removed");
      renderTelegramSettings(pane, meta);
    } catch (e) { toast(e.message, "error"); }
  };

  const chip = (ok, label) => h("span", { class: "chip" + (ok ? " chip-ok" : ""), text: label });
  paneInner(pane,
    pageHead(`Chat with the same control plane from Telegram. Messages go to the chat's current thread (its own sandbox); with none, ${HOME_NAME} answers or dispatches one. Only the user ids below are served.`),
    card("Bot", running ? `polling as @${status.username || "?"}` : (status.enabled ? "configured, not polling" : "off"),
      h("div", { class: "field" }, h("label", { text: "Bot token" }), token),
      h("div", { class: "hint", text: tokenHint }),
      h("div", { class: "row" }, check, result)),
    card("Allowed users", "anyone else is ignored",
      h("div", { class: "field" }, h("label", { text: "Telegram user ids" }), ids),
      h("div", { class: "hint", html: "Comma-separated numeric ids (ask <a href=\"https://t.me/userinfobot\" target=\"_blank\" rel=\"noopener\">@userinfobot</a>). Empty = the bot answers nobody." }),
      err,
      h("div", { class: "row" }, save, clear)),
    card("Status", null,
      h("div", { class: "row" },
        chip(!!status.enabled, status.enabled ? "token configured" : "no token"),
        chip(!!running, running ? "polling" : "not polling"),
        status.last_message_at ? h("span", { class: "hint", text: `last message ${new Date(status.last_message_at * 1000).toLocaleString()}` }) : null)));
}

/* ---------------- Notifications ---------------- */
/* "Thread finished" pushes. A bot of their own, separate from the Telegram
 * channel's: that one long-polls its token, and a push must never depend on
 * it. Only threads created with "notify me" are pushed. */
async function renderNotificationSettings(pane, meta) {
  const st = await api("/api/settings/notifications");
  meta.textContent = st.enabled ? "enabled" : "not configured";

  const tokenHint = st.bot_token
    ? `A token is configured (${st.bot_token.len} characters, from ${st.bot_token_source === "db" ? "the control plane" : "the environment"}). Leave blank to keep it.`
    : "No token yet — nothing is pushed. Create a bot with @BotFather (/newbot); it can be a different bot from the Telegram one.";
  const token = h("input", { class: "input", type: "password", placeholder: st.bot_token ? "••••••••  (leave blank to keep)" : "123456:AA…", autocomplete: "off", spellcheck: "false" });
  const ids = h("input", { class: "input", value: (st.chat_ids || []).join(", "), placeholder: "Your Telegram user id", autocomplete: "off", spellcheck: "false" });
  const err = h("div", { class: "inline-error" });
  const result = h("div", { class: "hint" });

  const check = h("button", { class: "btn btn-ghost", type: "button", text: "Check token" });
  check.onclick = async () => {
    check.disabled = true;
    result.textContent = "";
    try {
      const res = await api("/api/settings/notifications/check", { method: "POST", body: JSON.stringify({ bot_token: token.value.trim() || undefined }) });
      if (res.ok) { result.textContent = `Token is valid: @${res.username}`; toast(`@${res.username} is reachable`); }
      else { result.textContent = `Token check failed: ${res.error}`; toast("Token check failed", "error"); }
    } catch (e) { result.textContent = e.message; }
    finally { check.disabled = false; }
  };

  const save = h("button", { class: "btn btn-primary", type: "button", text: "Save" });
  save.onclick = async () => {
    err.textContent = "";
    const body = {};
    if (token.value.trim()) body.bot_token = token.value.trim();
    body.chat_ids = ids.value.split(",").map((x) => x.trim()).filter(Boolean);
    try {
      await api("/api/settings/notifications", { method: "PUT", body: JSON.stringify(body) });
      toast("Notification settings saved");
      renderNotificationSettings(pane, meta);
    } catch (e) { err.textContent = e.message; }
  };
  const clear = h("button", { class: "btn btn-ghost btn-danger-ghost", type: "button", text: "Remove stored token" });
  clear.onclick = async () => {
    const ok = await showModal({ title: "Remove the notify bot", body: "Forget the token stored in the control plane? Threads stop pushing until another one is saved (an environment token, NOTIFY_TELEGRAM_BOT_TOKEN, would take over).", okText: "Remove", okClass: "danger" });
    if (!ok) return;
    try {
      await api("/api/settings/notifications", { method: "PUT", body: JSON.stringify({ bot_token: null }) });
      toast("Token removed");
      renderNotificationSettings(pane, meta);
    } catch (e) { toast(e.message, "error"); }
  };

  paneInner(pane,
    pageHead("When a thread you asked to be notified about ends a turn, its title and outcome go to these chats. The bot here only sends: it does not answer messages, so it never interferes with the Telegram channel."),
    card("Notify bot", st.enabled ? "configured" : "off",
      h("div", { class: "field" }, h("label", { text: "Bot token" }), token),
      h("div", { class: "hint", text: tokenHint }),
      h("div", { class: "row" }, check, result)),
    card("Recipients", (st.chat_ids || []).length ? `${st.chat_ids.length} chat(s)` : "nobody",
      h("div", { class: "field" }, h("label", { text: "Chat ids" }), ids),
      h("div", { class: "hint", html: "Comma-separated. Your own id is your Telegram user id (ask <a href=\"https://t.me/userinfobot\" target=\"_blank\" rel=\"noopener\">@userinfobot</a>); a group is a negative id. Send the bot a message once so it may write to you." }),
      err,
      h("div", { class: "row" }, save, clear)));
}

/* ---------------- Memory & persona ---------------- */
const MEM_TABS = [
  { id: "memory", label: "MEMORY.md", hint: "Long-term memory injected into every session. The dreamer also rewrites it; saving overwrites the whole file." },
  { id: "soul", label: "SOUL.md", hint: "How the agent behaves. Pushed read-only into sandboxes at creation — new threads pick it up." },
  { id: "identity", label: "IDENTITY.md", hint: "Who the agent is. Pushed read-only into sandboxes at creation — new threads pick it up." },
  { id: "facts", label: "Facts", hint: "Declarative key → value notes the agent reads and writes." },
];

async function renderMemorySettings(pane, meta) {
  const mem = await api("/api/mem");
  settingsState.memory = mem;
  const s = mem.stats && mem.stats.user;
  const stats = h("div", { class: "stats" });
  if (s) {
    for (const [k, v] of [["Long-term memory", fmtBytes(s.long_term_size || 0)], ["History entries", s.history_entries || 0], ["Facts", s.sqlite_fact_count || 0]]) {
      stats.appendChild(h("div", { class: "stat" }, h("div", { class: "k", text: k }), h("div", { class: "v", text: String(v) })));
    }
  }
  const tabs = h("div", { class: "tabs", role: "tablist" });
  const hint = h("div", { class: "tab-hint" });
  const body = h("div", { class: "tab-body" });
  const textarea = h("textarea", { class: "input doc-editor", spellcheck: "false" });
  const saveBtn = h("button", { class: "btn btn-primary", type: "button", text: "Save document" });
  const factsPane = h("div", { class: "editor-form" });

  const docDirty = () => settingsState.memoryTab !== "facts" && textarea.value !== (settingsState.memory[settingsState.memoryTab] || "");

  const renderTab = () => {
    tabs.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.tab === settingsState.memoryTab));
    const tab = MEM_TABS.find((t) => t.id === settingsState.memoryTab);
    hint.textContent = tab.hint;
    body.innerHTML = "";
    if (settingsState.memoryTab === "facts") { renderFacts(); return; }
    textarea.value = settingsState.memory[settingsState.memoryTab] || "";
    body.append(textarea, h("div", { class: "row", style: "justify-content:flex-end" }, saveBtn));
  };

  const renderFacts = async () => {
    body.appendChild(h("div", { class: "hint", text: "Loading…" }));
    let facts;
    try { facts = (await api("/api/mem/facts")).facts; }
    catch (e) { body.innerHTML = ""; body.appendChild(h("div", { class: "inline-error", text: e.message })); return; }
    body.innerHTML = "";
    if (!facts.length) body.appendChild(emptyCard("No facts yet. Add declarative notes the agent should always know."));
    for (const fct of facts) {
      const actions = h("div", { class: "lr-actions" });
      const edit = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Edit" });
      edit.onclick = () => openFactForm(fct, renderFacts);
      const del = h("button", { class: "btn btn-ghost btn-sm btn-danger-ghost", type: "button", title: "Delete", html: icon("trash") });
      del.onclick = async () => {
        const ok = await showModal({ title: "Delete fact", body: `Delete fact “${fct.key}”?`, okText: "Delete", okClass: "danger" });
        if (!ok) return;
        try { await api(`/api/mem/facts/${encodeURIComponent(fct.key)}`, { method: "DELETE" }); renderFacts(); }
        catch (e) { toast(e.message, "error"); }
      };
      actions.append(edit, del);
      body.appendChild(h("div", { class: "list-row" },
        h("div", { class: "lr-main" },
          h("div", { class: "lr-title" }, h("span", { class: "mono", text: fct.key }), h("span", { class: "chip", text: fct.category || "general" })),
          h("div", { class: "lr-sub", text: fct.value })),
        actions));
    }
    const addBtn = h("button", { class: "btn btn-outline", type: "button", html: `${icon("plus")}<span>Add fact</span>` });
    addBtn.onclick = () => openFactForm(null, renderFacts);
    body.appendChild(h("div", { class: "row", style: "margin-top:6px" }, addBtn));

    // Facts written by sandbox agents are global upserts tagged with the
    // thread that wrote them; they are read-only here (the thread owns them).
    let threadFacts = [];
    try { threadFacts = (await api("/api/mem/thread-facts")).facts; } catch {}
    if (threadFacts.length) {
      body.appendChild(h("div", { class: "field-label", style: "margin-top:14px", text: "Written by agents" }));
      for (const fct of threadFacts) {
        const [category, threadId] = String(fct.category || "").split("@");
        const open = h("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Open thread" });
        open.onclick = () => go(`#/threads/${threadId}`);
        body.appendChild(h("div", { class: "list-row" },
          h("div", { class: "lr-main" },
            h("div", { class: "lr-title" }, h("span", { class: "mono", text: fct.key }), h("span", { class: "chip", text: category })),
            h("div", { class: "lr-sub", text: fct.value })),
          h("div", { class: "lr-actions" }, open)));
      }
    }
  };

  for (const t of MEM_TABS) {
    const b = h("button", { type: "button", role: "tab", dataset: { tab: t.id }, text: t.label });
    b.onclick = async () => {
      if (t.id === settingsState.memoryTab) return;
      if (docDirty()) {
        const ok = await showModal({ title: "Unsaved changes", body: `Discard unsaved edits to ${MEM_TABS.find((x) => x.id === settingsState.memoryTab).label}?`, okText: "Discard" });
        if (!ok) return;
      }
      settingsState.memoryTab = t.id;
      renderTab();
    };
    tabs.appendChild(b);
  }
  saveBtn.onclick = async () => {
    const kind = settingsState.memoryTab;
    try {
      await api(`/api/mem/docs/${kind}`, { method: "PUT", body: JSON.stringify({ content: textarea.value }) });
      settingsState.memory[kind] = textarea.value;
      toast("Saved — new sandboxes pick up persona changes at create time");
    } catch (e) { toast(e.message, "error"); }
  };

  paneInner(pane,
    pageHead("What the agent remembers, who it is and how it behaves. These files are the single source of truth pushed into every sandbox."),
    stats.children.length ? stats : null,
    h("div", { class: "card" }, tabs, hint, body));
  renderTab();
}

async function openFactForm(fact, done) {
  const key = h("input", { class: "input", placeholder: "favorite-lang", value: fact ? fact.key : "", autocomplete: "off" });
  const value = h("input", { class: "input", placeholder: "Rust", value: fact ? fact.value : "", autocomplete: "off" });
  const category = h("input", { class: "input", placeholder: "general", value: fact ? fact.category || "" : "", autocomplete: "off" });
  const err = h("div", { class: "inline-error" });
  const field = (label, el) => h("div", { class: "field" }, h("label", { text: label }), el);
  const form = h("div", { class: "editor-form" }, field("Key", key), field("Value", value), field("Category", category), err);
  const save = h("button", { class: "btn btn-primary", type: "button", text: fact ? "Save fact" : "Add fact" });
  const close = showEditorModal(fact ? "Edit fact" : "Add fact", form, save);
  save.onclick = async () => {
    err.textContent = "";
    try {
      const k = key.value.trim();
      if (!k) throw new Error("Key is required");
      await api("/api/mem/facts", { method: "POST", body: JSON.stringify({ key: k, value: value.value, category: category.value.trim() }) });
      // Renaming = upsert the new key, delete the old one.
      if (fact && fact.key !== k) await api(`/api/mem/facts/${encodeURIComponent(fact.key)}`, { method: "DELETE" });
      close();
      done();
    } catch (e) { err.textContent = e.message; }
  };
}

/* ---------------- GitHub ---------------- */
async function renderGithubSettings(pane, meta) {
  let s;
  try { s = await api("/api/github/status"); } catch (e) { s = { mode: "none", error: e.message }; }
  meta.textContent = s.mode === "user" ? (s.authorized ? "connected" : "not connected") : s.mode === "pat" ? "PAT" : "not configured";
  const statusChip = s.mode === "user" && s.authorized ? h("span", { class: "chip chip-ok", text: "Connected" })
    : s.mode === "pat" ? h("span", { class: "chip chip-ok", text: "Personal access token" })
    : h("span", { class: "chip chip-warn", text: "Not connected" });

  const rows = [];
  if (s.mode === "user" && s.authorized) {
    rows.push(h("div", { class: "list-row" },
      h("div", { class: "lr-main" },
        h("div", { class: "lr-title" }, h("span", { text: s.login || "GitHub account" }), h("span", { class: "chip", text: "GitHub App user token" })),
        h("div", { class: "lr-sub", text: "Commits and pull requests made by agents are attributed to this account. Tokens refresh automatically." }))));
  } else if (s.mode === "user") {
    const href = "/auth/github/start" + (token ? "?t=" + encodeURIComponent(token) : "");
    const btn = h("a", { class: "btn btn-primary", href: escapeHtml(href), html: `${icon("github")}<span>Connect GitHub</span>` });
    rows.push(h("div", { class: "list-row" },
      h("div", { class: "lr-main" },
        h("div", { class: "lr-title", text: "Authorize the GitHub App" }),
        h("div", { class: "lr-sub", text: "Grants an 8-hour user token that refreshes automatically, so agent commits carry your identity." })),
      btn));
  } else if (s.mode === "pat") {
    rows.push(h("div", { class: "list-row" },
      h("div", { class: "lr-main" },
        h("div", { class: "lr-title", text: `Personal access token${s.login ? " · " + s.login : ""}` }),
        h("div", { class: "lr-sub", text: "GITHUB_TOKEN from the control-plane env. The user token is preferred when both are set." }))));
  } else {
    rows.push(h("div", { class: "list-row" },
      h("div", { class: "lr-main" },
        h("div", { class: "lr-title", text: "Not configured" }),
        h("div", { class: "lr-sub", text: "Set GITHUB_APP_CLIENT_ID / GITHUB_APP_CLIENT_SECRET (or GITHUB_TOKEN) on the control plane." }))));
  }
  const picker = h("button", { class: "btn btn-outline", type: "button", html: `${icon("repo")}<span>Browse repositories</span>` });
  picker.onclick = () => openGithubPicker(pane);
  paneInner(pane,
    pageHead("How agents authenticate to GitHub for clones, pushes and pull requests.", picker),
    h("div", { class: "card" },
      h("div", { class: "card-head" }, h("h3", { text: "Connection" }), statusChip),
      h("div", { class: "card-body tight" }, rows)));
}

/* ---------------- Security ---------------- */
async function renderSecuritySettings(pane, meta) {
  const [health, mem] = await Promise.all([
    api("/api/health").catch(() => null),
    api("/api/settings/memory").catch(() => null),
  ]);
  meta.textContent = health ? "online" : "offline";

  // --- this browser's token (client side only) ---
  const value = token || "";
  const input = h("input", { class: "input", type: "password", value, placeholder: "leave empty for dev mode", autocomplete: "off" });
  const save = h("button", { class: "btn btn-primary", type: "button", text: "Save token" });
  save.onclick = async () => {
    token = input.value.trim();
    localStorage.setItem("ANKACLOUD_WEB_TOKEN", token || "-");
    if (token) headers.Authorization = "Bearer " + token;
    else delete headers.Authorization;
    toast("Token saved");
    // A saved token makes the rejected-browser notice obsolete; a wrong one
    // will re-arm it on the connection check below.
    document.querySelector(".token-notice")?.remove();
    state.tokenPrompted = false;
    try { await api("/api/threads?limit=1"); toast("Connection OK"); }
    catch (e) { toast(`Connection failed: ${e.message}`, "error"); }
    refreshThreads();
    refreshGithubStatus();
  };
  const forget = h("button", { class: "btn btn-ghost btn-danger-ghost", type: "button", text: "Sign out" });
  forget.onclick = () => {
    localStorage.removeItem("ANKACLOUD_WEB_TOKEN");
    token = null;
    delete headers.Authorization;
    location.reload();
  };

  // --- memory API (stored on the control plane) ---
  const memToken = h("input", { class: "input", type: "password", autocomplete: "new-password",
    placeholder: mem && mem.token ? `stored (${mem.token.len} chars) — leave blank to keep` : "openssl rand -hex 32",
    spellcheck: "false" });
  const publicUrl = h("input", { class: "input", placeholder: "https://ankacloud.example.com",
    value: mem ? mem.public_url || "" : "", autocomplete: "off", spellcheck: "false" });
  const memoryUrl = h("input", { class: "input", placeholder: "defaults to the public URL",
    value: mem && mem.memory_public_url !== (mem.public_url || "") ? mem.memory_public_url || "" : "",
    autocomplete: "off", spellcheck: "false" });
  const memErr = h("div", { class: "inline-error" });
  const memHint = h("div", { class: "help" });
  const syncHint = () => {
    const on = (mem && mem.token) || memToken.value.trim();
    memHint.textContent = on
      ? "Each sandbox receives HMAC(token, thread id), so it can only reach its own thread's memory. Changing the token invalidates sandboxes created with the old one; they pick it up when recreated."
      : "With no token the memory API stays disabled and each sandbox keeps ankaloop's local memory. Set one to give every sandbox the control plane's shared memory.";
  };
  memToken.oninput = syncHint;
  syncHint();
  const memCheckOut = h("div", { class: "hint" });
  const memCheck = h("button", { class: "btn btn-ghost", type: "button", text: "Check callback" });
  memCheck.onclick = async () => {
    memCheck.disabled = true;
    memErr.textContent = "";
    memCheckOut.textContent = "Checking the memory callback…";
    try {
      // Check the form's current (possibly unsaved) values, not the stored ones.
      const payload = { public_url: publicUrl.value.trim(), memory_public_url: memoryUrl.value.trim() };
      if (memToken.value.trim()) payload.token = memToken.value.trim();
      const res = await api("/api/settings/memory/check", { method: "POST", body: JSON.stringify(payload) });
      if (res.ok) {
        memCheckOut.textContent = `Reachable: ${res.url} — ${res.detail}`;
        toast("Memory callback OK");
      } else {
        memCheckOut.textContent = "";
        memErr.textContent = `Memory callback check failed${res.url ? ` (${res.url})` : ""}: ${res.error}`;
        toast("Memory callback check failed", "error");
      }
    } catch (e) {
      memCheckOut.textContent = "";
      memErr.textContent = e.message;
    } finally { memCheck.disabled = false; }
  };
  const memSave = h("button", { class: "btn btn-primary", type: "button", text: "Save memory settings" });
  memSave.onclick = async () => {
    memErr.textContent = "";
    memCheckOut.textContent = "";
    const body = { public_url: publicUrl.value.trim(), memory_public_url: memoryUrl.value.trim() };
    // a blank secret keeps the stored one (the placeholder already says so)
    if (memToken.value.trim()) body.token = memToken.value.trim();
    try {
      await api("/api/settings/memory", { method: "PUT", body: JSON.stringify(body) });
      toast("Memory settings saved — new sandboxes pick them up");
      renderSecuritySettings(pane, $("settings-meta"));
    } catch (e) { memErr.textContent = e.message; }
  };
  const memClear = h("button", { class: "btn btn-ghost btn-danger-ghost", type: "button", text: "Remove stored token" });
  memClear.onclick = async () => {
    const ok = await showModal({ title: "Remove the memory token",
      body: "Disable the memory API and fall back to the environment value, if any? Sandboxes created from now on keep their memory locally.",
      okText: "Remove", okClass: "danger" });
    if (!ok) return;
    try {
      await api("/api/settings/memory", { method: "PUT", body: JSON.stringify({ token: null }) });
      toast("Memory token removed");
      renderSecuritySettings(pane, $("settings-meta"));
    } catch (e) { toast(e.message, "error"); }
  };

  const source = (key) => (mem && mem[key] === "db" ? "set here" : mem && mem[key] === "env" ? "from the environment" : "not set");
  paneInner(pane,
    pageHead("Who may talk to this control plane, and how its sandboxes reach shared memory."),
    card("Web API token", "this browser", 
      h("div", { class: "field" }, h("label", { text: "Token" }), h("div", { class: "row" }, h("div", { class: "grow" }, input), save)),
      h("div", { class: "hint", text: "Stored in this browser only (localStorage). It is never sent anywhere except your control plane. An empty token on the control plane means the API is open — fine for local development only." }),
      h("div", { class: "row" }, forget)),
    card("Memory API", mem ? source("token_source") : null,
      h("div", { class: "field" }, h("label", { text: "HMAC token" }), memToken),
      h("div", { class: "field" }, h("label", { text: "Public URL" }), publicUrl,
        h("div", { class: "help", text: "How this control plane is reachable from the internet (OAuth callbacks and commit trailers also use it)." })),
      h("div", { class: "field" }, h("label", { text: "Memory API URL" }), memoryUrl,
        h("div", { class: "help", text: "Only when sandboxes reach the memory API somewhere other than the public URL." })),
      memHint, memErr, memCheckOut,
      h("div", { class: "row", style: "flex-wrap: wrap" }, memSave, memCheck, mem ? memClear : null)),
    card("Control plane", null,
      h("div", { class: "list-row" },
        h("div", { class: "lr-main" },
          h("div", { class: "lr-title" }, h("span", { class: "status-dot " + (health ? "running" : "error") }), h("span", { text: health ? "Healthy" : "Unreachable" })),
          h("div", { class: "lr-sub mono", text: location.origin + (health ? ` · v${health.version}` : "") })))));
}

boot();
