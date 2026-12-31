// The Jarvis website: same backend and same login as the phone app (core/appserver.py, /api/*).
// All text from the server goes in through textContent, never as HTML.

const GENERAL = "General";
const UPDATES = "updates";
const TICK = 3000;
const MAX_WAIT = 10 * 60 * 1000;   // stop waiting for a reply the connection lost track of
const LOST_AFTER = 60 * 1000;      // ...or for a message that never showed up on the server
const VOICE_OK = window.isSecureContext && !!navigator.mediaDevices?.getUserMedia;
const VOICE_HELP = "Voice needs the https address of this site.";
const COLORS = ["#2f6fed", "#30a46c", "#d6409f", "#f76b15", "#8e4ec6", "#0090ff", "#12a594"];
const ICONS = {
  mic: "M12 15a3.5 3.5 0 0 0 3.5-3.5v-6a3.5 3.5 0 0 0-7 0v6A3.5 3.5 0 0 0 12 15Zm6.5-3.5a1 1 0 1 0-2 0 4.5 4.5 0 0 1-9 0 1 1 0 1 0-2 0 6.5 6.5 0 0 0 5.5 6.4V20H9a1 1 0 1 0 0 2h6a1 1 0 1 0 0-2h-2v-2.1a6.5 6.5 0 0 0 5.5-6.4Z",
  send: "M3.4 20.6 22 12 3.4 3.4 3.4 10l12 2-12 2z",
  clip: "M16.5 6.5v10a4.5 4.5 0 0 1-9 0V5a3 3 0 0 1 6 0v10.5a1.5 1.5 0 0 1-3 0V6.5H9v9a3 3 0 0 0 6 0V5a4.5 4.5 0 0 0-9 0v11.5a6 6 0 0 0 12 0v-10z",
  phone: "M6.6 10.8a15 15 0 0 0 6.6 6.6l2.2-2.2a1 1 0 0 1 1-.25 11 11 0 0 0 3.6.6 1 1 0 0 1 1 1V20a1 1 0 0 1-1 1A17 17 0 0 1 3 4a1 1 0 0 1 1-1h3.5a1 1 0 0 1 1 1 11 11 0 0 0 .6 3.6 1 1 0 0 1-.25 1z",
  move: "M3 6a2 2 0 0 1 2-2h4.6a2 2 0 0 1 1.4.6L12.4 6H19a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zm9.3 4.3a1 1 0 0 0 0 1.4l.3.3H8a1 1 0 1 0 0 2h4.6l-.3.3a1 1 0 0 0 1.4 1.4l2-2a1 1 0 0 0 0-1.4l-2-2a1 1 0 0 0-1.4 0z",
  close: "M18.3 5.7a1 1 0 0 0-1.4 0L12 10.6 7.1 5.7a1 1 0 0 0-1.4 1.4l4.9 4.9-4.9 4.9a1 1 0 1 0 1.4 1.4l4.9-4.9 4.9 4.9a1 1 0 0 0 1.4-1.4L13.4 12l4.9-4.9a1 1 0 0 0 0-1.4Z",
  stop: "M6 6h12v12H6z",
  doc: "M6 2h8l6 6v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2Zm7 1.5V9h5.5L13 3.5ZM8 13h8v1.6H8V13Zm0 3.4h8V18H8v-1.6Z",
  trash: "M6 7h12v13a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2V7Zm3-4h6l1 1h4v2H4V4h4l1-1Zm1 6v9h2V9h-2Zm4 0v9h2V9h-2Z",
};

const store = {
  get(key) { try { return localStorage.getItem(key); } catch { return null; } },
  set(key, value) { try { localStorage.setItem(key, value); } catch { /* still works this session */ } },
  drop(key) { try { localStorage.removeItem(key); } catch { /* nothing to drop */ } },
};

const AUTH_RETRY_MS = 1200;
const AUTH_FAIL_MIN_COUNT = 3;
const AUTH_FAIL_GRACE_MS = 20000;

let session = store.get("jarvis.session");
let authFailSince = 0;
let authFailCount = 0;
let projects = [];
let chats = [];            // the chats of the project on screen
let chatsOf = null;
let open = null;           // the chat on screen: {id, project, msgs, key, found}
function loadUnreadItems() {
  try {
    const raw = store.get("jarvis.unread_items");
    if (raw != null) {
      const arr = JSON.parse(raw);
      if (Array.isArray(arr)) return arr.filter(x => x && typeof x.ts === "number");
    }
  } catch { /* ignore broken storage */ }
  return null;
}

let unreadItems = loadUnreadItems();
let unread = unreadItems ? unreadItems.length : (Number(store.get("jarvis.unread")) || 0);
let workers = null;
let employees = null;      // GET /api/employees (null until loaded or when the server lacks it)
let ticks = 0;
let timer = null;
const waiting = new Map(); // chat id -> {since, text, voice, lost, at}: a message Jarvis is answering
const thinking = new Map(); // chat id -> {step, steps, started, elapsed, expanded}: live thinking progress (ticket 60966222)
let thinkingPollTimer = null;
const stopping = new Set();
const drafts = new Map();
const images = new Map();  // image name -> a promise of its blob: URL
const boards = new Map();  // project -> the last /api/board answer, so a board opens at once
let boardOn = null;        // the board on screen: {project, find, adding}

// --- small helpers ---------------------------------------------------------------------------

function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") el.className = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key === "text") el.textContent = value;
    else if (value === true) el.setAttribute(key, "");
    else if (value !== false && value != null) el.setAttribute(key, value);
  }
  el.append(...kids.filter(k => k != null));
  return el;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

function avatar(name) {
  let sum = 0;
  for (const c of name) sum = (sum * 31 + c.codePointAt(0)) % 9973;
  const el = h("span", { class: "avatar", text: [...name][0]?.toUpperCase() || "?", "aria-hidden": "true" });
  el.style.background = COLORS[sum % COLORS.length];
  return el;
}

function toast(text, onclick) {
  const el = h(onclick ? "button" : "div", { class: "toast", text });
  if (onclick) el.addEventListener("click", () => { el.remove(); onclick(); });
  document.getElementById("toasts").append(el);
  setTimeout(() => el.remove(), onclick ? 20000 : 6000);
}

function ago(seconds) {
  if (!seconds) return "";
  const gone = Date.now() / 1000 - seconds;
  if (gone < 60) return "now";
  if (gone < 3600) return `${Math.floor(gone / 60)}m`;
  if (gone < 86400) return `${Math.floor(gone / 3600)}h`;
  return new Date(seconds * 1000).toLocaleDateString([], { month: "short", day: "numeric" });
}

function clock(seconds) {
  const when = new Date(seconds * 1000);
  const time = when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return when.toDateString() === new Date().toDateString()
    ? time : `${when.toLocaleDateString([], { month: "short", day: "numeric" })}, ${time}`;
}

const chatLink = (project, id) => `#/c/${encodeURIComponent(project)}/${encodeURIComponent(id)}`;
const projectLink = project => `#/p/${encodeURIComponent(project)}`;
const boardLink = project => `#/b/${encodeURIComponent(project)}`;
const ticketLink = (project, ref) => `#/b/${encodeURIComponent(project)}/${encodeURIComponent(ref)}`;   // a ticket opens inside its project's board
const about = name => projects.find(p => p.name === name)?.about || "";

function device() {
  const ua = navigator.userAgent;
  const browser = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox" : /Chrome\//.test(ua) ? "Chrome"
    : /Safari\//.test(ua) ? "Safari" : "browser";
  const system = /iPhone|iPad/.test(ua) ? "iPhone" : /Android/.test(ua) ? "Android" : /Mac/.test(ua) ? "Mac"
    : /Windows/.test(ua) ? "Windows" : /Linux/.test(ua) ? "Linux" : "computer";
  return `Website: ${browser} on ${system}`;
}

// --- talking to Jarvis -----------------------------------------------------------------------

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
    // Cloudflare gives up on slow answers and connections drop, while Jarvis keeps working on it.
    this.unsure = status === 0 || status === 502 || status === 504 || (status >= 520 && status <= 524);
  }
}

function resetAuthFailures() {
  authFailSince = 0;
  authFailCount = 0;
}

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

async function request(path, { method = "GET", json, raw } = {}) {
  const usedSession = session;
  const doFetch = () => {
    const headers = {};
    if (session) headers.Authorization = `Bearer ${session}`;
    if (json) headers["Content-Type"] = "application/json";
    return fetch(path, { method, headers, body: json ? JSON.stringify(json) : raw });
  };
  let res;
  try {
    res = await doFetch();
  } catch {
    throw new ApiError("Can't reach Jarvis.", 0);
  }
  if (res.status === 401 && usedSession && session === usedSession && path !== "/api/logout" && !path.startsWith("/api/login")) {
    const body = await res.clone().json().catch(() => null);
    if (body?.revoked === true) {
      endSession();
      throw new ApiError("Please log in again.", 401);
    }
    await sleep(AUTH_RETRY_MS);
    if (!session || session !== usedSession) {
      throw new ApiError("Please log in again.", 401);
    }
    try {
      res = await doFetch();
    } catch {
      throw new ApiError("Can't reach Jarvis.", 0);
    }
    if (res.status === 401) {
      const retryBody = await res.clone().json().catch(() => null);
      if (retryBody?.revoked === true) {
        endSession();
        throw new ApiError("Please log in again.", 401);
      }
      const now = Date.now();
      if (!authFailSince) authFailSince = now;
      authFailCount += 1;
      if (authFailCount >= AUTH_FAIL_MIN_COUNT && now - authFailSince >= AUTH_FAIL_GRACE_MS) {
        endSession();
        throw new ApiError("Please log in again.", 401);
      }
      offline(true);
      throw new ApiError("Reconnecting to Jarvis…", 401);
    }
  }
  if (res.status !== 401 && res.status < 500) resetAuthFailures();
  if (res.ok) offline(false);
  return res;
}

async function api(path, options) {
  const res = await request(path, options);
  const body = await res.json().catch(() => null);
  if (!res.ok) throw new ApiError(body?.error || `Jarvis said ${res.status}.`, res.status);
  return body;
}

function endSession() {
  resetAuthFailures();
  session = null;
  store.drop("jarvis.session");
  offline(false);
  for (const url of images.values()) url.then(URL.revokeObjectURL, () => {});
  images.clear();
  waiting.clear();
  thinking.clear();
  clearTimeout(thinkingPollTimer);
  thinkingPollTimer = null;
  stopping.clear();
  open = null;
  chatsOf = null;
  clearInterval(timer);
  showLogin();
}

function image(name) {
  if (!images.has(name)) {
    const url = request(`/api/images/${encodeURIComponent(name)}`).then(async res => {
      if (!res.ok) throw new ApiError("no image", res.status);
      return URL.createObjectURL(await res.blob());
    });
    url.catch(() => images.delete(name));
    images.set(name, url);
  }
  return images.get(name);
}

// --- login -----------------------------------------------------------------------------------

function showLogin() {
  const error = h("p", { class: "error", role: "alert" });
  const code = h("input", {
    class: "field code", inputmode: "numeric", autocomplete: "one-time-code", maxlength: "6",
    placeholder: "000000", "aria-label": "Login code",
  });
  const ask = h("button", { class: "btn primary", type: "button", text: "Send a code to my Telegram" });
  const go = h("button", { class: "btn primary", type: "submit", text: "Log in" });
  const again = h("button", { class: "link small", type: "button", text: "Send a new code" });
  const hint = h("p", { class: "muted", text: "Log in with a code from your Telegram." });
  const second = [code, go, again];

  const stage = sent => {
    second.forEach(el => el.classList.toggle("hide", !sent));
    ask.classList.toggle("hide", sent);
    if (sent) {
      hint.textContent = "Type the 6-digit code Jarvis sent to your Telegram.";
      code.focus();
    }
  };
  const start = async () => {
    error.textContent = "";
    ask.disabled = again.disabled = true;
    try {
      await api("/api/login/start", { method: "POST", json: { device: device() } });
      stage(true);
    } catch (e) {
      error.textContent = e.message;
    }
    ask.disabled = again.disabled = false;
  };
  const submit = async event => {
    event.preventDefault();
    if (go.classList.contains("hide")) return start();
    error.textContent = "";
    go.disabled = true;
    try {
      const res = await api("/api/login", { method: "POST", json: { code: code.value.trim(), device: device() } });
      resetAuthFailures();
      session = res.token;
      store.set("jarvis.session", session);
      await showApp();
    } catch (e) {
      error.textContent = e.message;
      code.select();
    }
    go.disabled = false;
  };

  ask.addEventListener("click", start);
  again.addEventListener("click", start);
  document.getElementById("root").replaceChildren(h("main", { class: "login" },
    h("form", { onsubmit: submit }, h("img", { src: "icon.svg", alt: "" }), h("h1", { text: "Jarvis" }),
      hint, ask, code, go, error, again)));
  stage(false);
}

// --- the screens -----------------------------------------------------------------------------

async function showApp() {
  document.getElementById("root").replaceChildren(h("div", { class: "shell", id: "shell", "data-view": "home" },
    h("section", { class: "pane side", id: "side" }),
    h("section", { class: "pane chats", id: "chats" }),
    h("section", { class: "pane main", id: "main" })));
  renderSide();
  try {
    projects = await api("/api/projects");
  } catch (e) {
    if (e.status === 401 && !session) return;
    offline(true);
  }
  renderSide();
  clearInterval(timer);
  timer = setInterval(tick, TICK);
  route();
  pollWorkers();
  pollNews();
}

function offline(on) {
  const bar = document.getElementById("offline");
  if (on && !bar) document.body.append(h("div", { class: "offline", id: "offline", text: "Can't reach Jarvis. Trying again…" }));
  if (!on) bar?.remove();
}

function activeStatusSummary(w) {
  if (!w) return "";
  const lim = w.limits || {};
  const model = w.active_model_label || lim.active_model_label || lim.active_model || w.active_model || "";
  const acct = w.active_account || lim.active_account || "";
  return [model, acct].filter(Boolean).join(" · ");
}

// Where the project list is scrolled to. Kept here, not read off the list, because the list is rebuilt on
// every route change and on phones it is hidden (reads 0) while a project's chats are on screen.
let sideScroll = 0;
document.addEventListener("scroll", e => {
  if (e.target?.matches?.("#side .list")) sideScroll = e.target.scrollTop;
}, true);

function renderSide() {
  const side = document.getElementById("side");
  if (!side) return;
  const here = location.hash;
  const count = workers?.count || 0;
  const updates = chatLink(GENERAL, UPDATES);
  const statusSummary = activeStatusSummary(workers);
  side.replaceChildren(
    h("header", { class: "top" },
      h("img", { class: "brand-mark", src: "icon.svg", alt: "" }),
      h("div", { class: "grow" },
        h("h1", { class: "brand", text: "Jarvis" }),
        workers?.node ? h("div", { class: "sub server", title: "The server Jarvis is running on", text: `Running on ${workers.node}` }) : null,
        statusSummary ? h("div", { class: "sub", title: statusSummary, text: statusSummary }) : null)),
    h("nav", { class: "list", "aria-label": "Jarvis" },
      h("a", { class: `row ${here === updates ? "on" : ""}`, href: updates },
        avatar("Updates"),
        h("span", { class: "grow" }, h("div", { class: "name", text: "Notifications" }),
          h("div", { class: "about", text: "Ticket news and questions" })),
        unread ? h("span", { class: "badge", text: String(unread) }) : null),
      h("a", { class: `row ${count ? "busy" : ""} ${here === "#/workers" ? "on" : ""}`, href: "#/workers" },
        h("span", { class: "dot" }),
        h("span", { class: "grow" }, h("div", { class: "name", text: "Employees" }),
          h("div", { class: "about", text: count ? `${count} running` : (workers?.limit_status || "Nobody is working") }))),
      h("a", { class: `row ${here === "#/mac" ? "on" : ""}`, href: "#/mac" },
        avatar("Mac"),
        h("span", { class: "grow" }, h("div", { class: "name", text: "Mac" }),
          h("div", { class: "about", text: "See and control its screen" }))),
      h("div", { class: "section", text: "Projects" }),
      ...projects.map(p => h("a", {
        class: `row ${p.name === activeProject() && !here.startsWith("#/workers") && here !== "#/mac" && here !== updates ? "on" : ""}`,
        href: projectLink(p.name),
      }, avatar(p.name), h("span", { class: "grow" }, h("div", { class: "name", text: p.name }),
        h("div", { class: "about", text: p.about }))))),
    h("footer", { class: "foot" }, h("button", { text: "Log out", onclick: logout })));
  // a rebuilt list starts at the top: put the remembered scroll back (ticket 7fe0ad32)
  const fresh = side.querySelector(".list");
  if (fresh && sideScroll) fresh.scrollTop = sideScroll;
  document.title = unread ? `(${unread}) Jarvis` : "Jarvis";
}

async function logout() {
  await api("/api/logout", { method: "POST" }).catch(() => {});
  if (session) endSession();
}

function parseRoute() {
  try {
    const [kind, one, two, three] = location.hash.slice(2).split("/").map(decodeURIComponent);
    if (kind === "p" && one) return { view: "chats", project: one };
    if (kind === "c" && one && two) return { view: "main", project: one, chat: two, answering: three || "" };
    if (kind === "workers") return { view: "main", workers: true, worker: one || "" };
    if (kind === "mac") return { view: "main", mac: true };
    if ((kind === "b" || kind === "t") && one) return { view: "main", project: one, board: true, ticket: two || "" };   // #/t/ is the old link to a ticket
  } catch { /* a broken link: go home */ }
  return { view: "home" };
}

const activeProject = () => parseRoute().project || GENERAL;

let lastHash = "";

function route() {
  const shell = document.getElementById("shell");
  if (!shell) return;
  const where = parseRoute();
  lastHash = location.hash;
  shell.dataset.view = where.view;
  shell.dataset.page = where.workers ? (where.worker ? "workers-open" : "workers") : where.board ? (where.ticket ? "board-open" : "board") : "";
  renderSide();
  renderChats(where.project || GENERAL);
  if (where.mac) showMac();
  else if (where.workers) showWorkers();
  else if (where.board) showBoard(where.project, where.ticket);
  else if (where.chat) showChat(where.project, where.chat, where.answering);
  else showNothing();
}

function showNothing() {
  open = null;
  document.getElementById("main").replaceChildren(
    h("div", { class: "empty", text: "Pick a chat, or start a new one." }));
}

async function renderChats(project) {
  const pane = document.getElementById("chats");
  if (chatsOf !== project) {
    chats = [];
    chatsOf = project;
    pane.replaceChildren(chatsTop(project), h("div", { class: "empty", text: "Loading…" }));
  }
  try {
    const items = (await api(`/api/chats?project=${encodeURIComponent(project)}`)).filter(c => c.id !== UPDATES);
    if (chatsOf !== project) return;
    chats = items;
    drawChats(project);
  } catch (e) {
    if ((e.status !== 401 || session) && chatsOf === project && !chats.length) {
      pane.replaceChildren(chatsTop(project), h("div", { class: "empty", text: e.message }));
    }
  }
}

function chatsTop(project) {
  return h("header", { class: "top" },
    h("button", { class: "back", "aria-label": "Back to projects", text: "‹", onclick: () => { location.hash = "#/"; } }),
    h("div", { class: "grow" }, h("h2", { text: project }), h("div", { class: "sub", text: about(project) })),
    h("button", { class: "new", title: "New chat", "aria-label": "New chat", text: "+", onclick: () => newChat(project) }));
}

function drawChats(project) {
  const title = document.getElementById("chat-title");
  const named = chats.find(c => c.id === open?.id);
  if (title && named) title.textContent = named.title;
  const rows = chats.map(c => h("div", { class: `chat-row ${c.id === open?.id ? "on" : ""}` },
    h("a", { class: "row", href: chatLink(project, c.id) },
      h("span", { class: "grow" }, h("div", { class: "name", text: c.title }), h("div", { class: "about", text: plainSnippet(c.last) || "No messages yet" })),
      h("span", { class: "when", text: ago(c.updated) })),
    h("button", { class: "row-del", type: "button", title: `Delete ${c.title}`, "aria-label": `Delete ${c.title}`, onclick: () => deleteSheet({ id: c.id, project, title: c.title }) }, icon("trash"))));
  const boardRow = project === GENERAL ? null : h("a", { class: `row ${location.hash.startsWith(boardLink(project)) ? "on" : ""}`, href: boardLink(project) },
    h("span", { class: "grow" }, h("div", { class: "name", text: "Board" }), h("div", { class: "about", text: "Tickets for this project" })));
  const was = document.querySelector("#chats nav.list")?.scrollTop || 0;   // a redraw keeps the list where it was
  document.getElementById("chats").replaceChildren(chatsTop(project), h("nav", { class: "list", "aria-label": `Chats in ${project}` }, boardRow,
    ...(rows.length ? rows : [h("div", { class: "empty", text: "No chats here yet." })])));
  document.querySelector("#chats nav.list").scrollTop = was;
}

async function newChat(project) {
  try {
    const chat = await api("/api/chats", { method: "POST", json: { project } });
    chats.unshift(chat);
    location.hash = chatLink(project, chat.id);
    pollProjects();
  } catch (e) {
    if (e.status !== 401 || session) toast(e.message);
  }
}

// --- a chat ----------------------------------------------------------------------------------

function showChat(project, id, answering = "") {
  if (open?.id === id && open.project === project && document.getElementById("messages")) {
    if (answering && open.answering?.ref !== answering) openAnswering(open, answering);
    return;
  }
  const chat = open = { id, project, msgs: [], key: null, found: true, pinned: true, newest: null, bubbles: new Map(), window: PAGE_MSGS };
  const title = id === UPDATES ? "Notifications" : chats.find(c => c.id === id)?.title || "Chat";
  document.getElementById("main").replaceChildren(
    h("header", { class: "top" },
      h("button", { class: "back", "aria-label": "Back to chats", text: "‹", onclick: () => { location.hash = projectLink(project); } }),
      h("div", { class: "grow" }, h("h2", { id: "chat-title", text: title }), h("div", { class: "sub", text: project })),
      id === UPDATES || project === GENERAL ? null : h("button", { class: "round", title: "AGENTS.md and skills", "aria-label": "AGENTS.md and skills", onclick: () => guideSheet(project) }, icon("doc")),
      id === UPDATES ? null : h("button", { class: "round", title: "Move to another project", "aria-label": "Move to another project", onclick: () => moveSheet(chat) }, icon("move")),
      id === UPDATES ? null : h("button", { class: "round", title: "Delete chat", "aria-label": "Delete chat", onclick: () => deleteSheet(chat) }, icon("trash")),
      h("button", { class: "round", title: "Call Jarvis", "aria-label": "Call Jarvis", onclick: () => startCall(chat) }, icon("phone"))),
    h("div", { class: "messages", id: "messages", role: "log", "aria-label": "Messages" },
      h("div", { class: "notice first", text: "Loading…" })),
    h("button", { class: "jump hide", id: "jump", text: "New message below", onclick: toBottom }),
    composer(chat));
  document.getElementById("messages").addEventListener("scroll", e => {
    chat.pinned = e.target.scrollHeight - e.target.scrollTop - e.target.clientHeight < 80;
    if (chat.pinned) document.getElementById("jump")?.classList.add("hide");
    if (e.target.scrollTop < 120 && chat.msgs.length > chat.window) showEarlier(chat, e.target);
  });
  document.getElementById("composer-text")?.focus();
  if (id === UPDATES) clearUnread();
  else pruneUnread();
  drawChatsIfOpen();
  loadMessages(chat);
  if (answering) openAnswering(chat, answering);
}

/** The chat was opened from a "Needs me" ticket's question (ticket 4a33b149): a bar above the input says which
 *  ticket and question he is answering, and what he sends goes with the ticket's ref. */
async function openAnswering(chat, ref) {
  try {
    const { ticket } = await api(`/api/tickets/${encodeURIComponent(ref)}`);
    if (ticket.jarvis !== "Needs me") return toast("That ticket isn't waiting for an answer any more.");
    chat.answering = { ref: ticket.ref, title: ticket.title, question: ticket.question || ticket.note || "" };
    chat.showAnswering?.();
  } catch { toast("Can't open that ticket's question."); }
}

function moveSheet(chat) {
  const close = () => { sheet.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = e => { if (e.key === "Escape") close(); };
  const pick = async name => {
    close();
    try {
      await api(`/api/chats/${encodeURIComponent(chat.id)}/move`, { method: "POST", json: { project: name } });
      toast(`Moved to ${name}.`);
      location.hash = chatLink(name, chat.id);
      pollProjects();
    } catch (e) {
      if (e.status !== 401 || session) toast(e.message);
    }
  };
  const rows = projects.filter(p => p.name !== chat.project).map(p => h("button", { class: "row", onclick: () => pick(p.name) },
    avatar(p.name), h("span", { class: "grow" }, h("div", { class: "name", text: p.name }), h("div", { class: "about", text: p.about }))));
  const sheet = h("div", { class: "sheet", role: "dialog", "aria-label": "Move this chat to a project", onclick: e => { if (e.target === sheet) close(); } },
    h("div", { class: "sheet-box" }, h("h2", { text: "Move this chat to" }), h("div", { class: "list" }, ...rows),
      h("button", { class: "btn", text: "Cancel", onclick: close })));
  document.addEventListener("keydown", onKey);
  document.body.append(sheet);
  sheet.querySelector(".row")?.focus();
}

/** A project's AGENTS.md and its own skills, to read (ticket 203660ef). Pressing one opens its full text. */
async function guideSheet(project) {
  const close = () => { sheet.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = e => { if (e.key === "Escape") close(); };
  const box = h("div", { class: "sheet-box wide" }, h("h2", { text: `${project}: AGENTS.md and skills` }), h("p", { class: "muted", text: "Loading…" }));
  const sheet = h("div", { class: "sheet", role: "dialog", "aria-label": "AGENTS.md and skills", onclick: e => { if (e.target === sheet) close(); } }, box);
  document.addEventListener("keydown", onKey);
  document.body.append(sheet);
  const closeBtn = () => h("button", { class: "btn", text: "Close", onclick: close });
  const reader = (title, text) => box.replaceChildren(h("h2", { text: title }),
    h("div", { class: "ticket-text md guide-text" }, rich(text)),
    h("button", { class: "btn", text: "Back", onclick: () => list(data) }), closeBtn());
  let data = null;
  const list = d => {
    const rows = [d.agents
      ? h("button", { class: "row", onclick: () => reader("AGENTS.md", d.agents.text) },
        h("span", { class: "grow" }, h("div", { class: "name", text: "AGENTS.md" }), h("div", { class: "about", text: d.agents.path })))
      : h("div", { class: "empty", text: d.note || "No AGENTS.md yet." })];
    rows.push(h("h2", { text: "Skills" }));
    if (d.skills.length) rows.push(...d.skills.map(k => h("button", { class: "row", onclick: async () => {
      try { reader(k.name, (await api(`/api/projects/${encodeURIComponent(project)}/guide?skill=${encodeURIComponent(k.name)}`)).text); }
      catch (e) { toast(e.message); }
    } }, h("span", { class: "grow" }, h("div", { class: "name", text: k.name }), h("div", { class: "about", text: k.description })))));
    else rows.push(h("div", { class: "empty", text: "This project has no skills." }));
    box.replaceChildren(h("h2", { text: `${project}: AGENTS.md and skills` }), h("div", { class: "list" }, ...rows), closeBtn());
  };
  try { data = await api(`/api/projects/${encodeURIComponent(project)}/guide`); list(data); }
  catch (e) { box.replaceChildren(h("h2", { text: project }), h("p", { class: "muted", text: e.message }), closeBtn()); }
}

function deleteSheet(chat) {
  if (!chat || chat.id === UPDATES) return;
  const title = chat.title || chats.find(c => c.id === chat.id)?.title || document.getElementById("chat-title")?.textContent || "this chat";
  const close = () => { sheet.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = e => { if (e.key === "Escape") close(); };
  const confirmBtn = h("button", { class: "btn danger", text: "Delete", onclick: async () => {
    confirmBtn.disabled = true;
    try {
      await api(`/api/chats/${encodeURIComponent(chat.id)}`, { method: "DELETE" });
      close();
      waiting.delete(chat.id);
      thinking.delete(chat.id);
      drafts.delete(chat.id);
      if (unreadItems) setUnreadItems(unreadItems.filter(item => item.chat !== chat.id));
      chats = chats.filter(c => c.id !== chat.id);
      if (open?.id === chat.id) {
        open = null;
        location.hash = projectLink(chat.project);
      }
      if (chatsOf === chat.project) drawChats(chat.project);
      pollProjects();
      toast("Chat deleted.");
    } catch (e) {
      confirmBtn.disabled = false;
      if (e.status !== 401 || session) toast(e.message);
    }
  } });
  const sheet = h("div", { class: "sheet", role: "dialog", "aria-label": "Delete chat", onclick: e => { if (e.target === sheet) close(); } },
    h("div", { class: "sheet-box" },
      h("h2", { text: "Delete chat?" }),
      h("p", { class: "muted", text: `Delete "${title}" and its messages? This can't be undone.` }),
      h("div", { class: "actions" },
        confirmBtn,
        h("button", { class: "btn", text: "Cancel", onclick: close }))));
  document.addEventListener("keydown", onKey);
  document.body.append(sheet);
  confirmBtn.focus();
}

/** Jarvis moved the chat while answering: follow it. */
function followChat(chat, project) {
  if (!project || project === chat.project) return;
  if (open === chat) location.hash = chatLink(project, chat.id);
  else chat.project = project;
}

function toBottom() {
  const box = document.getElementById("messages");
  if (box) box.scrollTop = box.scrollHeight;
}

function drawChatsIfOpen() {
  if (chats.length) drawChats(chatsOf);
}

function setUnreadItems(next) {
  unreadItems = next;
  unread = unreadItems.length;
  store.set("jarvis.unread_items", JSON.stringify(unreadItems));
  store.set("jarvis.unread", String(unread));
  renderSideKeepingScroll();
}

function clearUnread() {
  setUnreadItems([]);
}

function pruneUnread(reads = {}, unseenTs = null) {
  if (!unreadItems) return false;
  const updatesRead = Number(reads[UPDATES] || 0);
  const stillUnseen = unseenTs ? new Set(unseenTs) : null;
  const next = unreadItems.filter(item => {
    // the server decides what is still unseen (any device may have read it): never keep what it says is seen
    if (stillUnseen && !stillUnseen.has(item.ts)) return false;
    if (open?.id === UPDATES) return false;
    if (item.ts <= updatesRead) return false;
    if (item.chat) {
      if (open?.id === item.chat) return false;
      if (item.ts <= Number(reads[item.chat] || 0)) return false;
    }
    return true;
  });
  if (next.length !== unreadItems.length || unread !== next.length) {
    setUnreadItems(next);
    return true;
  }
  return false;
}

/** Tell the server this chat was read up to its newest message, so the phone and the Updates badge clear too. */
function reportRead(chat, msgs) {
  const ts = msgs.length ? Number(msgs[msgs.length - 1].ts) : 0;
  if (!ts || ts <= (chat.reportedRead || 0)) return;
  chat.reportedRead = ts;
  api(`/api/chats/${encodeURIComponent(chat.id)}/read`, { method: "POST", json: { ts } })
    .catch(() => { if (chat.reportedRead === ts) chat.reportedRead = 0; });
}

const PAGE_MSGS = 40;   // ticket 90432f01: the newest messages (and their images) load first; older ones as he scrolls up

/** Add an older page above what he reads; the message he's on stays where it is. */
function showEarlier(chat, box) {
  const height = box.scrollHeight;
  const top = box.scrollTop;
  chat.window += PAGE_MSGS;
  chat.key = null;
  drawMessages(chat);
  box.scrollTop = top + (box.scrollHeight - height);
}

async function loadMessages(chat) {
  try {
    const res = await request(`/api/chats/${encodeURIComponent(chat.id)}/messages`);
    const msgs = await res.json().catch(() => null);
    if (!res.ok) throw new ApiError(msgs?.error || `Jarvis said ${res.status}.`, res.status);
    if (open !== chat) return;
    chat.msgs = msgs;
    chat.found = true;
    offline(false);
    reportRead(chat, msgs);
    if (chat.id === UPDATES) {
      if (unread) clearUnread();
    } else if (msgs.length) {
      pruneUnread({ [chat.id]: msgs[msgs.length - 1].ts });
      if (unreadItems === null && unread > 0) pollNews();
    }

    const isAnswering = res.headers.get("X-Jarvis-Answering") === "true";
    const headerStep = res.headers.get("X-Jarvis-Step");
    if (isAnswering) {
      if (!thinking.has(chat.id)) {
        thinking.set(chat.id, {
          step: headerStep || "Jarvis is thinking…",
          steps: headerStep ? [headerStep] : [],
          started: Date.now() / 1000,
          elapsed: 0,
          expanded: false,
        });
      }
      scheduleThinkingPoll();
    } else if (!waiting.has(chat.id)) {
      thinking.delete(chat.id);
    }

    settle(chat);
    drawMessages(chat);
    chat.refreshComposer?.();
  } catch (e) {
    if (open !== chat || e.status === 401) return;
    if (e.status === 404) {
      chat.found = false;
      drawMessages(chat);
      chat.refreshComposer?.();
    } else if (e.unsure) {
      offline(true);
    }
  }
}

/** A reply the connection lost track of: see if it arrived, or give up on it. */
function settle(chat) {
  const wait = waiting.get(chat.id);
  if (!wait?.lost) return;
  const news = chat.msgs.filter(m => m.ts > wait.since);
  const mine = news.findIndex(m => m.role === "me");
  const gone = Date.now() - wait.at;
  if (mine >= 0 && news.slice(mine).some(m => m.role === "jarvis" && !m.pushed)) {
    waiting.delete(chat.id);
    thinking.delete(chat.id);
  } else if (gone > MAX_WAIT || (mine < 0 && gone > LOST_AFTER)) {
    waiting.delete(chat.id);
    thinking.delete(chat.id);
    toast(mine < 0 ? "That message didn't reach Jarvis. Try again." : "Still no reply from Jarvis.");
  }
}

function drawMessages(chat) {
  const box = document.getElementById("messages");
  if (!box) return;
  const wait = waiting.get(chat.id);
  const th = thinking.get(chat.id);
  const last = chat.msgs[chat.msgs.length - 1];
  const thKey = th ? `${th.step}|${th.steps?.length || 0}|${th.expanded ? 1 : 0}` : "";
  const key = `${chat.found}|${chat.window}|${chat.msgs.length}|${last?.ts}|${wait?.since}|${!!wait}|${thKey}|${chat.msgs.filter(m => m.decision).length}`;
  if (key === chat.key) return;
  const arrived = chat.newest !== null && last?.ts !== chat.newest;
  chat.newest = last?.ts ?? null;
  chat.key = key;

  // only the newest `window` messages are drawn, and built from the newest to the oldest so their images are
  // requested in that order; the page order stays oldest first
  const from = Math.max(0, chat.msgs.length - chat.window);
  const out = [];
  let before = chat.msgs.length > from ? chat.msgs[chat.msgs.length - 1].role : null;
  for (let i = chat.msgs.length - 1; i >= from; i--) {
    const m = chat.msgs[i];
    const id = `${m.ts}|${m.role}|${m.stale ? 1 : 0}|${m.decision || ""}`;   // keep drawn bubbles (redrawn images would jump the page); one turning old is redrawn
    const el = chat.bubbles.get(id) || bubble(m, i > 0 && chat.msgs[i - 1].role !== m.role);
    chat.bubbles.set(id, el);
    el.classList.remove("first");
    out.unshift(el);
  }
  if (wait) {
    const arrived = chat.msgs.some(m => m.role === "me" && m.ts > wait.since);
    if (!arrived) {
      out.push(bubble({ role: "me", text: wait.text, voice: wait.voice, reply: wait.reply }, before === "jarvis"));
      before = "me";
    }
  }
  if (th || wait) {
    out.push(thinkingCard(chat, th));
  }
  if (!out.length) {
    out.push(h("div", { class: "notice", text: chat.found ? "No messages yet. Say something." : "This chat isn't there." }));
  }
  out[0].classList.add("first");
  box.replaceChildren(...out);
  if (chat.pinned) toBottom();
  else if (arrived) document.getElementById("jump")?.classList.remove("hide");
}

function thinkingCard(chat, th) {
  const stepText = (th?.step || "").trim() || "Jarvis is thinking…";
  const steps = Array.isArray(th?.steps) ? th.steps : [];
  const expanded = !!th?.expanded;

  const pulse = h("span", { class: "thinking-pulse", "aria-hidden": "true", text: "⚡" });
  const title = h("span", { class: "thinking-title-text", text: "Jarvis is thinking" });
  const stopBtn = h("button", {
    class: "thinking-stop-btn",
    type: "button",
    title: "Stop thinking",
    "aria-label": "Stop thinking",
    onclick: () => stopJarvis(chat),
  }, h("span", { "aria-hidden": "true", text: "⏹" }), h("span", { text: "Stop" }));

  const header = h("div", { class: "thinking-header" }, pulse, title, stopBtn);
  const currentStep = h("div", { class: "thinking-step", text: stepText });

  const card = h("div", { class: "bubble gap thinking-card" }, header, currentStep);

  if (steps.length > 0) {
    const toggleBtn = h("button", {
      class: "thinking-toggle",
      type: "button",
      "aria-expanded": String(expanded),
      text: `Steps (${steps.length}) ${expanded ? "▴" : "▾"}`,
      onclick: () => {
        const item = thinking.get(chat.id);
        if (item) item.expanded = !expanded;
        else if (th) th.expanded = !expanded;
        drawMessages(chat);
      },
    });
    card.append(toggleBtn);

    if (expanded) {
      const items = steps.map(st => {
        const isActive = st === (th?.step || "").trim();
        return h("div", { class: `thinking-step-item ${isActive ? "active" : ""}` },
          h("span", { class: `thinking-step-icon ${isActive ? "active" : "done"}`, text: isActive ? "▶" : "✓" }),
          h("span", { class: "thinking-step-text", text: st }));
      });
      card.append(h("div", { class: "thinking-steps-list" }, ...items));
    }
  }

  return card;
}

async function checkThinking(chat) {
  if (!session || !chat) return;
  try {
    const data = await api(`/api/chats/${encodeURIComponent(chat.id)}/thinking`);
    if (data.answering) {
      const prev = thinking.get(chat.id);
      thinking.set(chat.id, {
        step: data.step || "Jarvis is thinking…",
        steps: Array.isArray(data.steps) ? data.steps : [],
        started: data.started || prev?.started || (Date.now() / 1000),
        elapsed: data.elapsed || 0,
        expanded: prev?.expanded ?? false,
      });
      if (open === chat) {
        drawMessages(chat);
        chat.refreshComposer?.();
      }
    } else {
      if (thinking.has(chat.id)) {
        thinking.delete(chat.id);
        if (open === chat) {
          await loadMessages(chat);
          drawMessages(chat);
          chat.refreshComposer?.();
        }
      }
    }
  } catch (e) {
    if (e.status === 401) return;
  }
}

function scheduleThinkingPoll() {
  if (thinkingPollTimer) return;
  thinkingPollTimer = setTimeout(async () => {
    thinkingPollTimer = null;
    if (open && (thinking.has(open.id) || waiting.has(open.id))) {
      await checkThinking(open);
      if (open && (thinking.has(open.id) || waiting.has(open.id))) {
        scheduleThinkingPoll();
      }
    }
  }, 1200);
}

async function stopJarvis(chat) {
  if (!chat || stopping.has(chat.id)) return;
  stopping.add(chat.id);
  toast("Stopping Jarvis…");
  thinking.delete(chat.id);
  waiting.delete(chat.id);
  if (open === chat) {
    drawMessages(chat);
    chat.refreshComposer?.();
  }
  try {
    await api(`/api/chats/${encodeURIComponent(chat.id)}/stop`, { method: "POST" });
  } catch (e) {
    if (e.status !== 401 || session) toast(e.message);
  } finally {
    stopping.delete(chat.id);
  }
  if (open === chat) {
    await loadMessages(chat);
    drawMessages(chat);
    chat.refreshComposer?.();
  }
}

function sizeText(bytes) {
  return bytes < 1e6 ? `${Math.max(1, Math.round(bytes / 1e3))} KB` : `${(bytes / 1e6).toFixed(1)} MB`;
}

/** A file from Jarvis: videos play here, everything else downloads. */
async function openFile(file, button) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = "Getting it…";
  try {
    const res = await request(`/api/files/${encodeURIComponent(file.name)}`);
    if (!res.ok) throw new ApiError("That file is gone.", res.status);
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const save = () => h("a", { class: "btn", href: url, download: file.title, text: "Save" });
    if (/\.(mp4|webm|mov|m4v)$/i.test(file.title)) {
      const video = new Blob([blob], { type: "video/mp4" });
      const playing = URL.createObjectURL(video);
      const close = () => { sheet.remove(); URL.revokeObjectURL(playing); URL.revokeObjectURL(url); };
      const sheet = h("div", { class: "sheet", role: "dialog", "aria-label": file.title, onclick: e => { if (e.target === sheet) close(); } },
        h("div", { class: "sheet-box wide" }, h("h2", { text: file.title }),
          h("video", { src: playing, controls: true, autoplay: true }), save(),
          h("button", { class: "btn", text: "Close", onclick: close })));
      document.body.append(sheet);
    } else {
      save().click();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
    }
  } catch (e) {
    if (e.status !== 401 || session) toast(e.message);
  }
  button.disabled = false;
  button.textContent = label;
}

/** Plain single-line preview of a markdown message (for reply quotes and chat list previews). */
function plainSnippet(raw) {
  return String(raw || "")
    .replace(/```[^\n]*\n?([\s\S]*?)```/g, "$1")
    // One char per step, never `[^()\s]+` inside `(...)+`: that nesting backtracks exponentially on an unclosed
    // link with a long URL (a chat preview cut at 120 chars) and froze the whole page.
    .replace(/!?\[([^\]]+)\]\((?:[^()\s]|\([^()\s]*\))+(?:\s+["'][^"']*["'])?\)/g, "$1")
    .replace(/^[ \t]*#{1,6}[ \t]+/gm, "")
    .replace(/^[ \t]*>[ \t]?/gm, "")
    .replace(/\*\*|__|~~|`/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

/** A short line for a quoted message (ticket 256550ce). */
function snippet(m) {
  const text = plainSnippet(m.text);
  if (text) return text.length > 120 ? `${text.slice(0, 120)}…` : text;
  if (m.images) return "📷 Image";
  if (m.files?.length) return `📎 ${m.files[0].title || m.files[0]}`;
  return "…";
}

function quoteOf(m) {
  return { role: m.role, text: m.text || "", ts: m.ts, ...(m.images?.length ? { images: m.images.length } : {}),
           ...(m.files?.length ? { files: m.files.map(f => f.title || f) } : {}) };
}

/** Tap a quote: scroll to the message it answers, and flash it. */
function jumpTo(ts) {
  const el = document.querySelector(`#messages .bubble[data-ts="${CSS.escape(String(ts))}"]`);
  if (!el) return toast("That message is too far back to show.");
  if (open) open.pinned = false;
  el.scrollIntoView({ block: "center", behavior: "smooth" });
  el.classList.remove("flash");
  void el.offsetWidth;
  el.classList.add("flash");
}

function bubble(m, gap) {
  // a report whose numbers are no longer current is greyed out (ticket 0a97efa8; the server decides)
  const el = h("div", { class: `bubble ${m.role === "me" ? "me" : ""} ${gap ? "gap" : ""} ${m.stale ? "stale" : ""}` });
  if (m.ts) el.dataset.ts = String(m.ts);
  if (m.ticket) {   // an answer to a "Needs me" ticket (ticket 4a33b149): which ticket and question, also after a reload
    el.append(h("a", { class: "quote ticket-quote", href: ticketLink(open?.project || "", m.ticket.ref), title: "Open the ticket" },
      h("b", { text: `Answer to ticket: ${m.ticket.title}` }), h("span", { text: m.ticket.question || "" })));
  }
  if (m.reply) {
    el.append(h("button", { class: "quote", title: "Show that message", onclick: () => jumpTo(m.reply.ts) },
      h("b", { text: m.reply.role === "me" ? "You" : "Jarvis" }), h("span", { text: snippet(m.reply) })));
  }
  if (m.images?.length) {   // ticket ba35f881: small thumbnails with the text right below; a click opens the slideshow
    const urls = m.images.map(name => image(name));
    el.append(h("div", { class: "gallery" }, ...m.images.map((name, i) => {
      const pic = h("button", { class: "gthumb", type: "button", "aria-label": `Open image ${i + 1} of ${m.images.length}`,
        onclick: () => slideshow(urls, i) }, h("img", { alt: "" }));
      urls[i].then(url => { pic.firstChild.src = url; }, () => pic.replaceWith(h("div", { class: "muted small", text: "Image not available" })));
      return pic;
    })));
  }
  if (m.text) el.append(h("div", { class: "text md" }, rich(m.text)));
  if (m.confirm) {   // "do you understand?" (ticket 66278e59): Approve / Decline once; then which one he chose
    el.append(m.decision
      ? h("div", { class: `decision ${m.decision}`, text: m.decision === "approve" ? "✓ Approved" : "✗ Declined" })
      : h("div", { class: "decide" },
        ...[["approve", "Approve"], ["decline", "Decline"]].map(([d, label]) => h("button", { class: `decide-btn ${d}`, text: label,
          onclick: () => { if (open && !waiting.has(open.id)) send(open, "", null, [], quoteOf(m), "", d); } }))));
  }
  for (const file of m.files || []) {
    const btn = h("button", { class: "file", text: `${file.title} · ${sizeText(file.size)}`, onclick: () => openFile(file, btn) });
    el.append(btn);
  }
  const from = m.chat_title ? `from ${m.chat_title}` : "";
  const read = m.report?.read_at ? `${m.stale ? "old data · " : ""}data read ${clock(m.report.read_at)}` : "";
  const meta = [read, m.voice ? "voice" : "", m.ts ? clock(m.ts) : "sending"].filter(Boolean).join(" · ");
  const replyBtn = m.ts ? h("button", { class: "reply-btn", title: "Reply to this message", "aria-label": "Reply to this message",
    text: "↩ Reply", onclick: () => open?.startReply?.(m) }) : null;
  el.append(h("div", { class: "meta" }, replyBtn, from && m.chat_project ? h("a", { href: chatLink(m.chat_project, m.chat), text: from }) : from,
    from ? " · " : "", meta));
  return el;
}

/** The message's images large over the chat; ‹ › or the arrow keys move, Esc / ✕ / a click on the backdrop close.
 *  It's an overlay, so the chat underneath keeps its scroll position. */
function slideshow(urls, start) {
  let at = start;
  const img = h("img", { alt: "" });
  const count = h("div", { class: "lb-count" });
  const show = async () => {
    count.textContent = `${at + 1} / ${urls.length}`;
    const shown = at;
    img.removeAttribute("src");
    try { const url = await urls[at]; if (shown === at) img.src = url; } catch { count.textContent += " · image not available"; }
  };
  const move = by => { if (urls.length > 1) { at = (at + by + urls.length) % urls.length; show(); } };
  const close = () => { box.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = e => {
    if (e.key === "Escape") close();
    else if (e.key === "ArrowLeft") move(-1);
    else if (e.key === "ArrowRight") move(1);
  };
  const nav = (text, label, by, cls) => h("button", { class: `lb-btn ${cls}`, type: "button", "aria-label": label, text,
    onclick: e => { e.stopPropagation(); move(by); } });
  const box = h("div", { class: "lightbox", role: "dialog", "aria-label": "Image viewer", onclick: close },
    img, count,
    h("button", { class: "lb-btn lb-close", type: "button", "aria-label": "Close image", text: "✕", onclick: close }),
    ...(urls.length > 1 ? [nav("‹", "Previous image", -1, "lb-prev"), nav("›", "Next image", 1, "lb-next")] : []));
  let x0 = null;   // swipe on a phone
  box.addEventListener("touchstart", e => { x0 = e.touches[0].clientX; }, { passive: true });
  box.addEventListener("touchend", e => {
    if (x0 === null) return;
    const dx = e.changedTouches[0].clientX - x0;
    x0 = null;
    if (Math.abs(dx) > 50) { move(dx < 0 ? 1 : -1); e.preventDefault(); }
  });
  document.addEventListener("keydown", onKey);
  document.body.append(box);
  show();
}

/** Jarvis Markdown -> DOM nodes (safe: textContent only, never innerHTML). */
function rich(text) {
  const out = document.createDocumentFragment();
  const normalized = String(text || "").replace(/\r\n?/g, "\n");
  if (!normalized.trim()) return out;
  renderBlocks(normalized.split("\n"), out);
  return out;
}

const FENCE_RE = /^ {0,3}(`{3,}|~{3,})(.*)$/;
const HR_RE = /^ {0,3}(?:(\*[ \t]*){3,}|(-[ \t]*){3,}|(_[ \t]*){3,})$/;
const HEADING_RE = /^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$/;
const QUOTE_RE = /^ {0,3}>[ \t]?(.*)$/;
const UL_RE = /^([ \t]*)(?:[-*+]|•)[ \t]+(.*)$/;
const OL_RE = /^([ \t]*)(\d{1,9})([.)])[ \t]+(.*)$/;
const TABLE_SEP_CELL_RE = /^:?-{1,}:?$/;
const MD_ESCAPABLE = new Set("\\`*_{}[]()#+-.!~|<>");

function indentOf(line) {
  let n = 0;
  for (const ch of line) {
    if (ch === " ") n += 1;
    else if (ch === "\t") n += 2;
    else break;
  }
  return n;
}

function dedentBy(line, n) {
  let removed = 0;
  let idx = 0;
  while (idx < line.length && removed < n) {
    if (line[idx] === " ") { removed += 1; idx += 1; }
    else if (line[idx] === "\t") { removed += 2; idx += 1; }
    else break;
  }
  return line.slice(idx);
}

function matchListItem(line) {
  let m = line.match(UL_RE);
  if (m) {
    const indent = indentOf(m[1]);
    return { indent, kind: "ul", start: 1, contentIndent: indent + 2, text: m[2] };
  }
  m = line.match(OL_RE);
  if (m) {
    const indent = indentOf(m[1]);
    return { indent, kind: "ol", start: Number(m[2]), contentIndent: indent + m[2].length + 2, text: m[4] };
  }
  return null;
}

function matchFence(line) {
  const m = line.match(FENCE_RE);
  if (!m) return null;
  const fence = m[1];
  const info = m[2].trim();
  if (fence[0] === "`" && info.includes("`")) return null;
  return { ch: fence[0], len: fence.length, lang: info.split(/\s+/)[0] || "" };
}

function splitTableRow(line) {
  const cells = [];
  let cur = "";
  for (let i = 0; i < line.length; i++) {
    if (line[i] === "\\" && line[i + 1] === "|") {
      cur += "|";
      i += 1;
    } else if (line[i] === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += line[i];
    }
  }
  cells.push(cur.trim());
  if (line.trimStart().startsWith("|") && cells[0] === "") cells.shift();
  if (line.trimEnd().endsWith("|") && cells.length && cells[cells.length - 1] === "") cells.pop();
  return cells;
}

function parseTableAlign(lines, i) {
  if (i + 1 >= lines.length) return null;
  if (!lines[i].includes("|") || !lines[i + 1].includes("|")) return null;
  const header = splitTableRow(lines[i]);
  const sep = splitTableRow(lines[i + 1]);
  if (!header.length || sep.length !== header.length) return null;
  const aligns = [];
  for (const cell of sep) {
    if (!TABLE_SEP_CELL_RE.test(cell)) return null;
    const left = cell.startsWith(":");
    const right = cell.endsWith(":");
    aligns.push(left && right ? "center" : right ? "right" : left ? "left" : "");
  }
  return { header, aligns };
}

function isBlockStart(lines, i) {
  const line = lines[i];
  if (!line || /^[ \t]*$/.test(line)) return false;
  return !!(
    matchFence(line) ||
    HR_RE.test(line) ||
    HEADING_RE.test(line) ||
    QUOTE_RE.test(line) ||
    matchListItem(line) ||
    parseTableAlign(lines, i)
  );
}

function renderBlocks(lines, out) {
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (/^[ \t]*$/.test(line)) {
      i += 1;
      continue;
    }

    const fence = matchFence(line);
    if (fence) {
      i += 1;
      const code = [];
      const closeRe = new RegExp(`^ {0,3}${fence.ch}{${fence.len},}[ \\t]*$`);
      while (i < lines.length && !closeRe.test(lines[i])) {
        code.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      const pre = h("pre");
      if (fence.lang) pre.dataset.lang = fence.lang;
      pre.append(h("code", { text: code.join("\n") }));
      out.append(pre);
      continue;
    }

    if (HR_RE.test(line)) {
      out.append(h("hr"));
      i += 1;
      continue;
    }

    const hm = line.match(HEADING_RE);
    if (hm) {
      const heading = h(`h${hm[1].length}`);
      inline(hm[2], heading);
      out.append(heading);
      i += 1;
      continue;
    }

    if (QUOTE_RE.test(line)) {
      const qLines = [];
      while (i < lines.length) {
        const qm = lines[i].match(QUOTE_RE);
        if (!qm) break;
        qLines.push(qm[1]);
        i += 1;
      }
      const bq = h("blockquote");
      renderBlocks(qLines, bq);
      out.append(bq);
      continue;
    }

    const tbl = parseTableAlign(lines, i);
    if (tbl) {
      const theadRow = h("tr");
      tbl.header.forEach((cell, col) => {
        const th = h("th", tbl.aligns[col] ? { style: `text-align:${tbl.aligns[col]}` } : {});
        inline(cell, th);
        theadRow.append(th);
      });
      const tbody = h("tbody");
      i += 2;
      while (i < lines.length && !/^[ \t]*$/.test(lines[i]) && lines[i].includes("|")) {
        if (matchFence(lines[i]) || HEADING_RE.test(lines[i]) || HR_RE.test(lines[i]) || QUOTE_RE.test(lines[i])) break;
        const cells = splitTableRow(lines[i]);
        const tr = h("tr");
        for (let col = 0; col < tbl.header.length; col++) {
          const td = h("td", tbl.aligns[col] ? { style: `text-align:${tbl.aligns[col]}` } : {});
          inline(cells[col] ?? "", td);
          tr.append(td);
        }
        tbody.append(tr);
        i += 1;
      }
      out.append(h("div", { class: "md-table-wrap" }, h("table", {}, h("thead", {}, theadRow), tbody)));
      continue;
    }

    const lm = matchListItem(line);
    if (lm) {
      i = renderList(lines, i, lm.indent, lm.kind, lm.start, out);
      continue;
    }

    const para = [line];
    i += 1;
    while (i < lines.length && !/^[ \t]*$/.test(lines[i]) && !isBlockStart(lines, i)) {
      para.push(lines[i]);
      i += 1;
    }
    const p = h("p");
    inline(para.join("\n"), p);
    out.append(p);
  }
}

function renderList(lines, i, baseIndent, kind, start, out) {
  const listEl = h(kind, kind === "ol" && start !== 1 ? { start: String(start) } : {});
  while (i < lines.length) {
    if (/^[ \t]*$/.test(lines[i])) {
      let k = i + 1;
      while (k < lines.length && /^[ \t]*$/.test(lines[k])) k += 1;
      const nextItem = k < lines.length ? matchListItem(lines[k]) : null;
      if (!nextItem || nextItem.indent !== baseIndent || nextItem.kind !== kind) break;
      i = k;
    }
    const item = matchListItem(lines[i]);
    if (!item || item.indent !== baseIndent || item.kind !== kind) break;

    const itemLines = [item.text];
    i += 1;
    while (i < lines.length) {
      if (/^[ \t]*$/.test(lines[i])) {
        let k = i + 1;
        while (k < lines.length && /^[ \t]*$/.test(lines[k])) k += 1;
        if (k >= lines.length) break;
        const km = matchListItem(lines[k]);
        if ((km && km.indent > baseIndent) || (!km && indentOf(lines[k]) >= baseIndent + 2)) {
          itemLines.push("");
          i += 1;
          continue;
        }
        break;
      }
      const next = matchListItem(lines[i]);
      if (next) {
        if (next.indent <= baseIndent) break;
        itemLines.push(dedentBy(lines[i], Math.min(next.indent, item.contentIndent)));
        i += 1;
        continue;
      }
      if (isBlockStart(lines, i) && indentOf(lines[i]) <= baseIndent) break;
      itemLines.push(dedentBy(lines[i], item.contentIndent));
      i += 1;
    }

    while (itemLines.length && /^[ \t]*$/.test(itemLines[itemLines.length - 1])) itemLines.pop();
    const li = h("li");
    let target = li;
    const task = itemLines[0]?.match(/^\[([ xX])\][ \t]+(.*)$/);
    if (task) {
      li.className = "md-task";
      itemLines[0] = task[2];
      target = h("span", { class: "md-task-body" });
      li.append(h("input", { type: "checkbox", disabled: true, ...(task[1] !== " " ? { checked: true } : {}) }), target);
    }

    const hasBlank = itemLines.some(l => /^[ \t]*$/.test(l));
    if (!hasBlank && !isBlockStart(itemLines, 0)) {
      let splitAt = itemLines.findIndex((l, idx) => idx > 0 && isBlockStart(itemLines, idx));
      if (splitAt === -1) splitAt = itemLines.length;
      inline(itemLines.slice(0, splitAt).join("\n"), target);
      if (splitAt < itemLines.length) renderBlocks(itemLines.slice(splitAt), target);
    } else {
      renderBlocks(itemLines, target);
    }
    listEl.append(li);
  }
  out.append(listEl);
  return i;
}

// Endings a bare address must have to be a web address, so file names (appserver.py, README.md) never become
// links (ticket 0de513e6; the app's Ui.kt findLinks uses the same rule).
const WEB_ENDINGS = "com|org|net|io|uz|ru|dev|app|ai|me|co|uk|de|info|xyz|site|online|tech|gg|tv|ly|tj|kz|kg|su|eu|us|biz|pro|link|page|live|cloud|store|shop|blog";
const LINK = new RegExp(`https?:\\/\\/[^\\s<>()\\]*\`]+|(?<![@\\w./-])(?:[a-z0-9-]+\\.)+(?:${WEB_ENDINGS})\\b(?:\\/[^\\s<>()\\]*\`]*)?`, "gi");

// A ticket ref: 8 hex characters with a digit, standing alone (not inside a longer word, hash, path, link or
// branch name). Pressing one opens that ticket (ticket 4dfd84c0; the app's Ui.kt does the same).
const TICKET_REF = /(?<![\w./:#@-])(?=[0-9a-f]*\d)[0-9a-f]{8}(?![\w/-])(?!\.\w)/g;

async function openTicketRef(ref) {
  try {
    const { ticket } = await api(`/api/tickets/${encodeURIComponent(ref)}`);
    location.hash = ticketLink(ticket.project || open?.project || "", ticket.ref || ref);
  } catch (e) {
    if (e.status === 404) toast(`${ref} isn't a ticket`);
    else if (e.status !== 401 || session) toast(e.message);
  }
}

/** Text with each ticket ref in it as a pressable link. */
function refify(text, out) {
  let at = 0;
  for (const m of text.matchAll(TICKET_REF)) {
    out.append(text.slice(at, m.index));
    at = m.index + m[0].length;
    const ref = m[0].toLowerCase();
    out.append(h("a", { class: "ticket-ref", href: "#", title: "Open the ticket", onclick: e => { e.preventDefault(); openTicketRef(ref); } }, m[0]));
  }
  out.append(text.slice(at));
}

/** Text with its web addresses as links: full ones, and bare ones like taxi-plan.sanjarbek17.uz (opened as https). */
function linkify(text, out) {
  let at = 0;
  for (const m of text.matchAll(LINK)) {
    const shown = m[0].replace(/[.,;:!?'"]+$/, "");
    if (!shown) continue;
    refify(text.slice(at, m.index), out);
    at = m.index + shown.length;
    const href = /^https?:/i.test(shown) ? shown : `https://${shown}`;
    out.append(h("a", { href, target: "_blank", rel: "noopener noreferrer", text: shown }));
  }
  refify(text.slice(at), out);
}

function appendText(text, out, allowLinks = true) {
  const parts = text.split("\n");
  parts.forEach((part, idx) => {
    if (idx > 0) out.append(h("br"));
    if (!part) return;
    if (allowLinks) linkify(part, out);
    else out.append(part);
  });
}

function findClosingTicks(text, from, count) {
  let j = from;
  while (j < text.length) {
    if (text[j] === "`") {
      let run = 0;
      while (j + run < text.length && text[j + run] === "`") run += 1;
      if (run === count) return j;
      j += run;
    } else {
      j += 1;
    }
  }
  return -1;
}

function parseLinkAt(text, start) {
  const isImage = text[start] === "!";
  const bracketStart = isImage ? start + 1 : start;
  if (text[bracketStart] !== "[") return null;

  let j = bracketStart + 1;
  let depth = 1;
  let bracketEnd = -1;
  while (j < text.length) {
    if (text[j] === "\\" && j + 1 < text.length) { j += 2; continue; }
    if (text[j] === "\n" && text[j + 1] === "\n") return null;
    if (text[j] === "`") {
      let ticks = 0;
      while (j + ticks < text.length && text[j + ticks] === "`") ticks += 1;
      const close = findClosingTicks(text, j + ticks, ticks);
      if (close !== -1) { j = close + ticks; continue; }
      j += ticks;
      continue;
    }
    if (text[j] === "[") depth += 1;
    else if (text[j] === "]") {
      depth -= 1;
      if (depth === 0) { bracketEnd = j; break; }
    }
    j += 1;
  }
  if (bracketEnd === -1 || text[bracketEnd + 1] !== "(") return null;

  let k = bracketEnd + 2;
  while (k < text.length && /[ \t]/.test(text[k])) k += 1;
  let url = "";
  if (text[k] === "<") {
    k += 1;
    const urlStart = k;
    while (k < text.length && text[k] !== ">" && text[k] !== "\n") k += 1;
    if (text[k] !== ">") return null;
    url = text.slice(urlStart, k);
    k += 1;
  } else {
    let parenDepth = 0;
    while (k < text.length) {
      const ch = text[k];
      if (ch === "\\" && k + 1 < text.length && !/\s/.test(text[k + 1])) {
        url += text[k + 1];
        k += 2;
        continue;
      }
      if (ch === "(") { parenDepth += 1; url += ch; k += 1; continue; }
      if (ch === ")") {
        if (parenDepth === 0) break;
        parenDepth -= 1;
        url += ch;
        k += 1;
        continue;
      }
      if (/\s/.test(ch)) break;
      url += ch;
      k += 1;
    }
  }
  if (!url) return null;

  while (k < text.length && /[ \t]/.test(text[k])) k += 1;
  let title = "";
  if ((text[k] === '"' || text[k] === "'") && k + 1 < text.length) {
    const q = text[k];
    k += 1;
    const tStart = k;
    while (k < text.length && text[k] !== q && text[k] !== "\n") {
      if (text[k] === "\\" && k + 1 < text.length) k += 2;
      else k += 1;
    }
    if (text[k] !== q) return null;
    title = text.slice(tStart, k);
    k += 1;
    while (k < text.length && /[ \t]/.test(text[k])) k += 1;
  }
  if (text[k] !== ")") return null;
  return { isImage, label: text.slice(bracketStart + 1, bracketEnd), url: url.trim(), title, endIndex: k + 1 };
}

function fileRefNode(filePath, label, title) {
  let clean = filePath;
  if (/^file:\/\//i.test(clean)) {
    clean = clean.replace(/^file:\/\//i, "");
    try { clean = decodeURIComponent(clean); } catch { /* keep as-is */ }
  }
  const copy = () => {
    navigator.clipboard?.writeText?.(clean).then(
      () => toast(`Copied path: ${clean}`),
      () => toast(clean),
    ) ?? toast(clean);
  };
  const span = h("span", {
    class: "md-file",
    role: "button",
    tabindex: "0",
    title: title ? `${title} (${clean})` : clean,
    onclick: copy,
    onkeydown: e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); copy(); } },
  });
  if (label) inline(label, span, { inLink: true });
  else span.textContent = clean;
  return span;
}

function renderParsedLink(link, out) {
  const { isImage, label, url, title } = link;
  if (/^(?:https?:\/\/|mailto:)/i.test(url)) {
    const a = h("a", {
      href: url,
      target: "_blank",
      rel: "noopener noreferrer",
      ...(title || isImage ? { title: title || url } : {}),
    });
    if (label) inline(label, a, { inLink: true });
    else a.textContent = url;
    out.append(a);
    return;
  }
  if (url.startsWith("#/")) {
    const a = h("a", { href: url, ...(title ? { title } : {}) });
    if (label) inline(label, a, { inLink: true });
    else a.textContent = url;
    out.append(a);
    return;
  }
  if (/^(?:javascript|data|vbscript):/i.test(url)) {
    inline(label || url, out, { inLink: true });
    return;
  }
  out.append(fileRefNode(url, label, title));
}

function findInlineClose(text, from, delim) {
  const isUnder = delim[0] === "_";
  let j = from;
  while (j <= text.length - delim.length) {
    if (text[j] === "\\" && j + 1 < text.length) { j += 2; continue; }
    if (text[j] === "`") {
      let ticks = 0;
      while (j + ticks < text.length && text[j + ticks] === "`") ticks += 1;
      const close = findClosingTicks(text, j + ticks, ticks);
      if (close !== -1) { j = close + ticks; continue; }
      j += ticks;
      continue;
    }
    if (text[j] === "[" || (text[j] === "!" && text[j + 1] === "[")) {
      const link = parseLinkAt(text, j);
      if (link) { j = link.endIndex; continue; }
    }
    if (text.startsWith(delim, j)) {
      const prev = j > 0 ? text[j - 1] : "";
      const next = text[j + delim.length] || "";
      if (prev && !/\s/.test(prev) && (!isUnder || !/\w/.test(next))) return j;
    }
    j += 1;
  }
  return -1;
}

function inline(text, out, opts = {}) {
  let i = 0;
  let buf = "";
  const flush = () => {
    if (!buf) return;
    appendText(buf, out, !opts.inLink);
    buf = "";
  };

  while (i < text.length) {
    const ch = text[i];

    if (ch === "\\" && i + 1 < text.length && MD_ESCAPABLE.has(text[i + 1])) {
      buf += text[i + 1];
      i += 2;
      continue;
    }

    if (ch === "`") {
      let ticks = 0;
      while (i + ticks < text.length && text[i + ticks] === "`") ticks += 1;
      const close = findClosingTicks(text, i + ticks, ticks);
      if (close !== -1) {
        flush();
        let code = text.slice(i + ticks, close).replace(/\n/g, " ");
        if (code.length >= 2 && code.startsWith(" ") && code.endsWith(" ") && /[^ ]/.test(code)) {
          code = code.slice(1, -1);
        }
        const codeEl = h("code");
        if (opts.inLink) codeEl.textContent = code; else refify(code, codeEl);
        out.append(codeEl);
        i = close + ticks;
        continue;
      }
      buf += text.slice(i, i + ticks);
      i += ticks;
      continue;
    }

    if (ch === "<" && !opts.inLink) {
      const am = text.slice(i).match(/^<((?:https?:\/\/|mailto:)[^\s<>]+)>/i);
      if (am) {
        flush();
        out.append(h("a", { href: am[1], target: "_blank", rel: "noopener noreferrer", text: am[1] }));
        i += am[0].length;
        continue;
      }
    }

    if ((ch === "[" || (ch === "!" && text[i + 1] === "[")) && !opts.inLink) {
      const link = parseLinkAt(text, i);
      if (link) {
        flush();
        renderParsedLink(link, out);
        i = link.endIndex;
        continue;
      }
    }

    const tri = text.slice(i, i + 3);
    if ((tri === "***" || tri === "___") && text[i + 3] && !/\s/.test(text[i + 3])) {
      const prev = i > 0 ? text[i - 1] : "";
      if (tri[0] !== "_" || !/\w/.test(prev)) {
        const close = findInlineClose(text, i + 3, tri);
        if (close > i + 3) {
          flush();
          const strong = h("strong");
          const em = h("em");
          inline(text.slice(i + 3, close), em, opts);
          strong.append(em);
          out.append(strong);
          i = close + 3;
          continue;
        }
      }
    }

    const dbl = text.slice(i, i + 2);
    if ((dbl === "**" || dbl === "__" || dbl === "~~") && text[i + 2] && !/\s/.test(text[i + 2])) {
      const prev = i > 0 ? text[i - 1] : "";
      if (dbl[0] !== "_" || !/\w/.test(prev)) {
        const close = findInlineClose(text, i + 2, dbl);
        if (close > i + 2) {
          flush();
          const el = h(dbl === "~~" ? "del" : "strong");
          inline(text.slice(i + 2, close), el, opts);
          out.append(el);
          i = close + 2;
          continue;
        }
      }
    }

    if ((ch === "*" || ch === "_") && text[i + 1] && !/\s/.test(text[i + 1]) && text[i + 1] !== ch) {
      const prev = i > 0 ? text[i - 1] : "";
      if (ch !== "_" || !/\w/.test(prev)) {
        const close = findInlineClose(text, i + 1, ch);
        if (close > i + 1) {
          flush();
          const el = h("em");
          inline(text.slice(i + 1, close), el, opts);
          out.append(el);
          i = close + 1;
          continue;
        }
      }
    }

    buf += ch;
    i += 1;
  }
  flush();
}

function composer(chat) {
  const text = h("textarea", {
    id: "composer-text", rows: "1", placeholder: "Message Jarvis", "aria-label": "Message", maxlength: "20000",
  });
  const sendBtn = h("button", { class: "round primary", title: "Send", "aria-label": "Send" }, icon("send"));
  const micBtn = h("button", { class: "round", title: "Voice message", "aria-label": "Voice message" }, icon("mic"));
  const stopBtn = h("button", {
    class: "round danger hide",
    type: "button",
    title: "Stop thinking",
    "aria-label": "Stop thinking",
    onclick: () => stopJarvis(chat),
  }, icon("stop"));
  // photos (ticket 5d5a2c64): the clip button, pasting, or dropping them on the chat
  const picker = h("input", { type: "file", accept: "image/*", multiple: true, class: "hide" });
  const clipBtn = h("button", { class: "round", title: "Attach images", "aria-label": "Attach images", onclick: () => picker.click() }, icon("clip"));
  const tray = h("div", { class: "tray", "aria-label": "Images to send" });
  const form = h("div", { class: "composer" }, clipBtn, picker, text, micBtn, sendBtn, stopBtn);
  const pending = [];          // [{file, url}] waiting to be sent

  const attach = files => {
    for (const file of files) {
      if (!file.type.startsWith("image/")) continue;
      if (file.size > 20e6) { toast(`${file.name || "That image"} is too big (20 MB at most).`); continue; }
      if (pending.length >= 10) { toast("Ten images at a time."); break; }
      const item = { file, url: URL.createObjectURL(file) };
      pending.push(item);
      tray.append(h("div", { class: "thumb" }, h("img", { src: item.url, alt: "" }),
        h("button", { "aria-label": "Remove image", text: "×", onclick: e => {
          pending.splice(pending.indexOf(item), 1);
          URL.revokeObjectURL(item.url);
          e.currentTarget.parentElement.remove();
          refresh();
        } })));
    }
    refresh();
    text.focus();
  };
  picker.addEventListener("change", () => { attach([...picker.files]); picker.value = ""; });
  text.addEventListener("paste", e => {
    const files = [...(e.clipboardData?.files || [])].filter(f => f.type.startsWith("image/"));
    if (files.length) { e.preventDefault(); attach(files); }
  });
  const onDrop = e => {
    if (![...(e.dataTransfer?.types || [])].includes("Files")) return;
    e.preventDefault();
    if (e.type === "drop") attach([...e.dataTransfer.files]);
  };
  queueMicrotask(() => {
    for (const el of [document.getElementById("messages"), box]) {
      el?.addEventListener("dragover", onDrop);
      el?.addEventListener("drop", onDrop);
    }
  });

  const refresh = () => {
    text.style.height = "auto";
    text.style.height = `${Math.min(text.scrollHeight + 2, 180)}px`;
    const isThinking = thinking.has(chat.id) || waiting.has(chat.id);
    if (isThinking) {
      stopBtn.classList.remove("hide");
      sendBtn.classList.add("hide");
      micBtn.classList.add("hide");
    } else {
      stopBtn.classList.add("hide");
      const ready = !!text.value.trim() || pending.length > 0;
      sendBtn.classList.toggle("hide", !ready);
      micBtn.classList.toggle("hide", ready);
    }
    if (text.value) drafts.set(chat.id, text.value);
    else drafts.delete(chat.id);
  };
  chat.refreshComposer = refresh;
  const submit = async () => {
    const value = text.value.trim();
    if (!value && !pending.length) return;
    if (waiting.has(chat.id) || thinking.has(chat.id)) return toast("Jarvis is still answering the last one.");
    if (sendBtn.disabled) return;
    let images = [];
    if (pending.length) {
      sendBtn.disabled = true;
      try {
        for (const item of pending) images.push((await api("/api/uploads", { method: "POST", raw: item.file })).name);
      } catch (e) {
        sendBtn.disabled = false;
        if (e.status !== 401 || session) toast(e.message);
        return;                          // the images stay in the tray to try again
      }
      sendBtn.disabled = false;
      for (const item of pending) URL.revokeObjectURL(item.url);
      pending.length = 0;
      tray.replaceChildren();
    }
    text.value = "";
    refresh();
    send(chat, value, null, images, chat.takeReply(), chat.takeAnswering());
  };

  text.value = drafts.get(chat.id) || "";
  text.addEventListener("input", refresh);
  text.addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      submit();
    }
  });
  sendBtn.addEventListener("click", submit);
  micBtn.addEventListener("click", () => record(chat, form, text));
  queueMicrotask(refresh);
  // replying to one message (ticket 256550ce): a bar above the input until it's sent or closed
  const replyBar = h("div", { class: "reply-bar hide" });
  const showReply = () => {
    const m = chat.replyTo;
    replyBar.classList.toggle("hide", !m);
    if (!m) return replyBar.replaceChildren();
    replyBar.replaceChildren(
      h("button", { class: "grow quote", title: "Show that message", onclick: () => jumpTo(m.ts) },
        h("b", { text: `Replying to ${m.role === "me" ? "yourself" : "Jarvis"}` }), h("span", { text: snippet(m) })),
      h("button", { class: "round", title: "Cancel reply", "aria-label": "Cancel reply", onclick: () => { chat.replyTo = null; showReply(); } }, icon("close")));
  };
  chat.startReply = m => { chat.replyTo = quoteOf(m); showReply(); text.focus(); };
  const answerBar = h("div", { class: "answer-bar hide" });
  chat.showAnswering = () => {
    const a = chat.answering;
    answerBar.classList.toggle("hide", !a);
    if (!a) return answerBar.replaceChildren();
    answerBar.replaceChildren(
      h("div", { class: "grow" },
        h("b", { text: `Answering ticket ${a.ref}: ${a.title}` }), h("div", { class: "q", text: a.question })),
      h("button", { class: "round", title: "Not an answer", "aria-label": "Stop answering this ticket", onclick: () => { chat.answering = null; chat.showAnswering(); } }, icon("close")));
    text.focus();
  };
  chat.takeAnswering = () => { const a = chat.answering; chat.answering = null; chat.showAnswering(); return a?.ref || ""; };
  if (chat.answering) queueMicrotask(chat.showAnswering);
  chat.takeReply = () => { const m = chat.replyTo; chat.replyTo = null; showReply(); return m; };
  text.addEventListener("keydown", e => { if (e.key === "Escape" && chat.replyTo) { chat.replyTo = null; showReply(); } });
  const box = h("div", { class: "composer-box" }, answerBar, replyBar, tray, form);
  return box;
}

async function send(chat, text, audio, images = [], reply = null, ticket = "", decision = "") {
  const known = open?.id === chat.id ? open.msgs : chat.msgs;
  const since = known[known.length - 1]?.ts || 0;
  const shown = text || (decision ? (decision === "approve" ? "Approve" : "Decline") : images.length > 1 ? `${images.length} images` : "Image");
  const wait = { since, text: audio ? "Voice message" : shown, voice: !!audio, lost: false, at: Date.now(), reply };
  waiting.set(chat.id, wait);
  thinking.set(chat.id, {
    step: "Jarvis is thinking…",
    steps: [],
    started: Date.now() / 1000,
    elapsed: 0,
    expanded: false,
  });
  scheduleThinkingPoll();
  drawMessages(chat);
  chat.refreshComposer?.();
  const path = `/api/chats/${encodeURIComponent(chat.id)}`;
  try {
    const res = audio
      ? await api(`${path}/voice${reply ? `?reply_to=${reply.ts}` : ""}`, { method: "POST", raw: audio })
      : await api(`${path}/messages`, { method: "POST", json: {
          text, ...(images.length ? { images } : {}), ...(reply ? { reply_to: reply.ts } : {}), ...(ticket ? { ticket } : {}), ...(decision ? { decision } : {}) } });
    waiting.delete(chat.id);
    thinking.delete(chat.id);
    if (audio && !res.heard) toast("Jarvis couldn't make out that voice message.");
    followChat(chat, res.chat_project || res.reply?.chat_project);
    if (res.command || res.reply?.command) pollWorkers();
  } catch (e) {
    thinking.delete(chat.id);
    if (e.status === 401) {
      if (!session) return;
      waiting.delete(chat.id);
      toast(e.message);
      if (open === chat) {
        drawMessages(chat);
        chat.refreshComposer?.();
      }
      return;
    }
    if (e.unsure) wait.lost = true;    // Jarvis may well be answering: the regular check picks it up
    else {
      waiting.delete(chat.id);
      toast(e.message);
    }
  }
  if (open === chat) await loadMessages(chat);
  if (open === chat && !waiting.has(chat.id)) drawMessages(chat);
  if (chatsOf === chat.project) renderChats(chat.project);
  pollProjects();
}

async function record(chat, form, text) {
  if (!VOICE_OK) return toast(VOICE_HELP);
  if (waiting.has(chat.id) || thinking.has(chat.id)) return toast("Jarvis is still answering the last one.");
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
  } catch {
    return toast("Jarvis needs the microphone for voice messages.");
  }
  const type = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"].find(t => MediaRecorder.isTypeSupported(t));
  const recorder = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
  const parts = [];
  const started = Date.now();
  let cancelled = false;
  const label = h("div", { class: "recording", role: "status", text: "0:00" });
  const counter = setInterval(() => {
    const seconds = Math.floor((Date.now() - started) / 1000);
    label.textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  }, 500);
  const saved = [...form.children];
  const done = keep => { cancelled = !keep; recorder.stop(); };
  form.replaceChildren(
    h("button", { class: "round", title: "Cancel", "aria-label": "Cancel recording", onclick: () => done(false) }, icon("close")),
    label,
    h("button", { class: "round primary", title: "Send voice message", "aria-label": "Send voice message", onclick: () => done(true) }, icon("send")));
  recorder.ondataavailable = e => parts.push(e.data);
  recorder.onstop = () => {
    clearInterval(counter);
    stream.getTracks().forEach(track => track.stop());
    form.replaceChildren(...saved);
    text.focus();
    const audio = new Blob(parts, { type: recorder.mimeType || type || "audio/webm" });
    if (!cancelled && audio.size) send(chat, "", audio, [], chat.takeReply?.());
  };
  recorder.start();
}

// --- a live call, over the same socket as the phone app ------------------------------------

async function startCall(chat) {
  if (!VOICE_OK) return toast(VOICE_HELP);
  if (document.getElementById("call")) return;
  const status = h("p", { class: "muted", role: "status", text: "Connecting…" });
  const lines = h("div", { class: "transcript" });
  const muteBtn = h("button", { class: "round", title: "Mute", "aria-label": "Mute", "aria-pressed": "false" }, icon("mic"));
  const endBtn = h("button", { class: "round danger", title: "Hang up", "aria-label": "Hang up" }, icon("close"));
  const overlay = h("div", { class: "call", id: "call", role: "dialog", "aria-label": "Call with Jarvis" },
    h("span", { class: "avatar", text: "J", "aria-hidden": "true" }), h("h1", { text: "Jarvis" }),
    chat.project !== GENERAL ? h("p", { class: "muted small", text: chat.project }) : null,
    status, lines, h("div", { class: "buttons" }, muteBtn, endBtn));
  document.body.append(overlay);

  let stream, ctx, ws, lock, node;
  let over = false;
  let playAt = 0;
  const stop = why => {
    if (over) return;
    over = true;
    status.textContent = why;
    node?.port.close();
    stream?.getTracks().forEach(track => track.stop());
    ctx?.close().catch(() => {});
    if (ws && ws.readyState < 2) ws.close(1000, "hang up");
    lock?.release().catch(() => {});
  };
  endBtn.addEventListener("click", () => {
    stop("Call ended");
    overlay.remove();
  });
  muteBtn.addEventListener("click", () => {
    const track = stream?.getAudioTracks()[0];
    if (!track) return;
    track.enabled = !track.enabled;
    muteBtn.classList.toggle("off", !track.enabled);
    muteBtn.setAttribute("aria-pressed", String(!track.enabled));
  });

  try {
    ctx = new AudioContext({ sampleRate: 48000, latencyHint: "interactive" });   // while the click still counts
    ctx.resume().catch(() => {});
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    if (over) return stream.getTracks().forEach(track => track.stop());
    let source;
    try {
      source = ctx.createMediaStreamSource(stream);
    } catch {                       // Firefox wants the mic's own rate; the worklet resamples
      ctx.close().catch(() => {});
      ctx = new AudioContext({ latencyHint: "interactive" });
      source = ctx.createMediaStreamSource(stream);
    }
    ctx.resume().catch(() => {});
    await ctx.audioWorklet.addModule("mic-worklet.js");
    node = new AudioWorkletNode(ctx, "mic", { numberOfOutputs: 1 });
    const silent = ctx.createGain();
    silent.gain.value = 0;
    source.connect(node).connect(silent).connect(ctx.destination);
    lock = await navigator.wakeLock?.request("screen").catch(() => null);
  } catch (e) {
    stop(e.name === "NotAllowedError" ? "Jarvis needs the microphone for calls." : "Can't open the microphone.");
    return;
  }
  if (over) return;

  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const params = new URLSearchParams({ token: session, chat: chat.id });
  ws = new WebSocket(`${scheme}://${location.host}/api/call?${params}`);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => {
    if (over) return;
    status.textContent = "On the call";
    node.port.onmessage = e => { if (ws.readyState === 1) ws.send(e.data); };
  };
  ws.onmessage = e => {
    if (typeof e.data !== "string") {
      playAt = play(ctx, e.data, playAt);
      return;
    }
    try {
      const line = JSON.parse(e.data);
      lines.append(h("p", { text: `${line.who}: ${line.text}` }));
      lines.scrollTop = lines.scrollHeight;
    } catch { /* not a transcript line */ }
  };
  ws.onclose = e => {
    const reason = { 4401: "Please log in again.", 4409: "Jarvis is already on another call.", 4503: "Calls aren't up right now." };
    stop(reason[e.code] || (e.code === 1000 ? "Call ended" : "Lost Jarvis"));
    endBtn.setAttribute("aria-label", "Close");
    endBtn.title = "Close";
  };
}

/** 24 kHz mono s16 from Jarvis, one short piece after the other. Returns when the next one should start. */
function play(ctx, data, playAt) {
  if (ctx.state === "closed") return playAt;
  const pcm = new Int16Array(data);
  const buffer = ctx.createBuffer(1, pcm.length, 24000);
  const out = buffer.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) out[i] = pcm[i] / 32768;
  const piece = ctx.createBufferSource();
  piece.buffer = buffer;
  piece.connect(ctx.destination);
  const now = ctx.currentTime;
  const at = playAt > now && playAt < now + 0.6 ? playAt : now + 0.12;   // small cushion; never lag far behind
  piece.start(at);
  return at + buffer.duration;
}

// --- workers ---------------------------------------------------------------------------------

// --- boards ----------------------------------------------------------------------------------

const CLOSED = /^(done|shipped|complete|completed|cancelled|canceled|dropped|won't do|archived)$/i;
const STATUSES = ["To do", "In progress", "Test", "Done", "Dropped"];

function pill(jarvis) {
  if (!jarvis) return null;
  return h("span", { class: `pill ${jarvis.toLowerCase().replace(/\s/g, "-")}`, text: jarvis });
}

// The project's board page: the list on the left, the pressed ticket on the right, both inside the project (ticket c66eff13).
// #/b/<project> is the list; #/b/<project>/<ref> opens a ticket in the panel. Old #/t/<project>/<ref> links open the same.
function showBoard(project, ref = "") {
  open = null;
  if (boardOn?.project !== project) boardOn = { project, find: "", adding: false, ref: "" };
  boardOn.ref = ref;
  const split = document.getElementById("bsplit");
  if (split && split.dataset.project === project) {          // same board: only the panel changes, the list keeps its scroll
    split.dataset.open = ref ? "1" : "";
    drawBoard();
    drawTicketPane();
    return;
  }
  const chatsTab = h("a", { class: "tabbtn", href: projectLink(project), text: "Chats" });
  document.getElementById("main").replaceChildren(
    h("header", { class: "top bar" },
      h("a", { class: "backhome", href: "#/", text: "‹ Jarvis" }), h("span", { class: "sep", text: "|" }),
      h("div", { class: "grow" }, h("h2", { text: project })),
      h("nav", { class: "seg viewtabs", "aria-label": "Project" }, chatsTab, h("a", { class: "tabbtn on", href: boardLink(project), "aria-current": "page", text: "Board" })),
      h("button", { class: "new", title: "New ticket", "aria-label": "New ticket", text: "+", onclick: () => { boardOn.adding = !boardOn.adding; drawBoardForm(); } })),
    h("div", { class: "bsplit", id: "bsplit", "data-project": project, "data-open": ref ? "1" : "" },
      h("div", { class: "blist" },
        h("div", { class: "board-sub muted small", id: "board-sub" }),
        h("div", { class: "board-bar" },
          h("input", { class: "field", type: "search", placeholder: "Find a ticket", "aria-label": "Find a ticket", value: boardOn.find,
            oninput: e => { boardOn.find = e.target.value; drawBoard(); } }),
          h("div", { class: "seg", id: "board-views", role: "group", "aria-label": "Board view" })),
        h("div", { id: "board-form" }),
        h("div", { class: "board", id: "board" })),
      h("div", { class: "tpane", id: "tpane" })));
  drawBoardForm();
  drawBoard();
  drawTicketPane();
  loadBoard(project);
  if (!employees) pollWorkers();
}

async function loadBoard(project) {
  try {
    const data = await api(`/api/board?project=${encodeURIComponent(project)}`);
    boards.set(project, data);
    if (boardOn?.project === project) drawBoard();
  } catch (e) {
    const box = document.getElementById("board");
    if ((e.status !== 401 || session) && box && boardOn?.project === project && !boards.has(project)) box.replaceChildren(h("p", { class: "empty", text: e.message }));
  }
}

// The board's views (ticket db7f17c7, the same as the app's BoardActivity.viewSections, ticket bd877414).
const BOARD_VIEWS = [["status", "Status"], ["jarvis", "Jarvis"], ["recent", "Recent"], ["sprint", "Sprint"]];

/** [name, tickets][] for a view. Closed tickets (board status, or Jarvis Done) end up folded in "Closed" in every
 *  view but Recent: one list of everything, newest edit first. */
function viewSections(view, tickets, columns) {
  const isClosed = t => CLOSED.test(t.status || "") || /^done$/i.test(t.jarvis || "");
  const open = tickets.filter(t => !isClosed(t));
  const closed = tickets.filter(isClosed);
  const tail = closed.length ? [["Closed", closed]] : [];
  const nonEmpty = groups => groups.filter(([, rows]) => rows.length);
  if (view === "jarvis") {
    const order = ["Needs me", "Working", "Queued", "Failed"];
    const same = (a, b) => a.toLowerCase() === b.toLowerCase();
    return [...nonEmpty([
      ...order.map(s => [s, open.filter(t => same(t.jarvis || "", s))]),
      ["Other", open.filter(t => t.jarvis && !order.some(s => same(s, t.jarvis)))],
      ["Not for Jarvis", open.filter(t => !t.jarvis)],
    ]), ...tail];
  }
  if (view === "recent") return [["Newest first", [...tickets].sort((a, b) => (b.edited || "").localeCompare(a.edited || ""))]];
  if (view === "sprint") {
    const sprints = [...new Set(open.map(t => (t.sprint || "").trim()).filter(Boolean))].sort();
    return [...nonEmpty([...sprints.map(s => [s, open.filter(t => (t.sprint || "").trim() === s)]),
      ["No sprint", open.filter(t => !(t.sprint || "").trim())]]), ...tail];
  }
  // status: a section per open status, then one "Closed" for the finished ones (ticket ad3f2a0c)
  const closedCols = columns.filter(c => CLOSED.test(c));
  return nonEmpty([...columns.filter(c => !CLOSED.test(c)).map(c => [c, tickets.filter(t => (t.status || "No status") === c)]),
    ...(closedCols.length ? [["Closed", tickets.filter(t => closedCols.includes(t.status || "No status"))]] : [])]);
}

function drawBoard() {
  const box = document.getElementById("board");
  if (!box) return;
  const data = boards.get(boardOn.project);
  const view = store.get(`jarvis.boardview.${boardOn.project}`) || "status";
  document.getElementById("board-views")?.replaceChildren(...BOARD_VIEWS.map(([key, label]) =>
    h("button", { class: key === view ? "on" : "", text: label, "aria-pressed": String(key === view),
      onclick: () => { store.set(`jarvis.boardview.${boardOn.project}`, key); drawBoard(); } })));
  if (!data) { if (!box.firstChild) box.append(h("p", { class: "empty", text: "Loading…" })); return; }
  const open_ = data.tickets.filter(t => !CLOSED.test(t.status)).length;
  document.getElementById("board-sub").textContent = `${open_} open of ${data.tickets.length}${data.local ? "" : " · still on Notion"}`;
  const words = boardOn.find.toLowerCase().split(/\s+/).filter(Boolean);
  const shown = data.tickets.filter(t => words.every(w => `${t.title} ${t.ref} ${t.sprint}`.toLowerCase().includes(w)));
  const groups = viewSections(view, shown, data.columns);
  const folds = JSON.parse(store.get(`jarvis.folds.${boardOn.project}.${view}`) || store.get(`jarvis.folds.${boardOn.project}`) || "{}");
  const card = t => {
    const edited = view === "recent" && t.edited ? `edited ${ago(Date.parse(t.edited) / 1000)}` : "";
    const staff = employees ? employees.employees : [];
    return h("a", { class: `card${t.ref === boardOn.ref ? " on" : ""}`, href: ticketLink(boardOn.project, t.ref), "data-ref": t.ref, "aria-current": t.ref === boardOn.ref ? "true" : "false" },
      h("div", { class: "title", text: t.title || "Untitled" }),
      h("div", { class: "meta" }, pill(t.jarvis), t.employee ? h("span", { class: "muted", text: empName(t.employee, staff) }) : null, h("span", { class: "muted ref", text:
        [edited, view !== "status" && t.status, t.waits && `waits for ${t.waits}`, t.sprint, t.due && `due ${t.due.slice(0, 10)}`, t.ref].filter(Boolean).join(" · ") })));
  };
  const top = box.scrollTop;
  box.replaceChildren(...(groups.length ? groups.map(([name, rows]) => {
    if (view === "recent") return h("section", { class: "column" }, ...rows.map(card));
    const section = h("details", { class: "column", open: words.length > 0 || !(folds[name] ?? name === "Closed") },
      h("summary", {}, h("span", { text: name }), h("span", { class: "muted", text: String(rows.length) })),
      ...rows.map(card));
    section.addEventListener("toggle", () => {
      if (words.length) return;                        // opened by a search: not his choice
      folds[name] = !section.open;
      store.set(`jarvis.folds.${boardOn.project}.${view}`, JSON.stringify(folds));
    });
    return section;
  }) : [h("p", { class: "empty", text: words.length ? "No ticket matches that." : "No tickets here." })]));
  box.scrollTop = top;
}

function drawBoardForm() {
  const box = document.getElementById("board-form");
  if (!box) return;
  if (!boardOn.adding) { box.replaceChildren(); return; }
  const title = h("input", { class: "field", placeholder: "Title", "aria-label": "Title", maxlength: "200" });
  const text = h("textarea", { class: "field", rows: "4", placeholder: "What should be done", "aria-label": "What should be done" });
  const add = async queue => {
    if (!title.value.trim()) { title.focus(); return; }
    try {
      const { ticket } = await api("/api/board", { method: "POST", json: { project: boardOn.project, title: title.value, text: text.value, queue } });
      boardOn.adding = false;
      drawBoardForm();
      location.hash = ticketLink(ticket.project, ticket.ref);
    } catch (e) {
      if (e.status !== 401 || session) toast(e.message);
    }
  };
  box.replaceChildren(h("form", { class: "ticket-form", onsubmit: e => { e.preventDefault(); add(false); } }, title, text,
    h("div", { class: "actions" },
      h("button", { class: "btn", type: "submit", text: "Add" }),
      h("button", { class: "btn primary", type: "button", text: "Add and queue for Jarvis", onclick: () => add(true) }))));
  title.focus();
}

/** The ticket's acceptance criteria ("Done when: ..."), up to the next blank line or the Jarvis notes. */
function doneWhen(text) {
  const m = /^\s*(?:\*\*)?done when(?:\*\*)?:?\s*([\s\S]*?)(?:\n\s*\n|\nAssumed by Jarvis|\nSanjar's original|$)/im.exec(text || "");
  return m ? m[1].trim() : "";
}

function ticketTimes(data) {
  const t = data.ticket;
  const first = data.log?.[0]?.at || 0;
  const edited = Date.parse(t.edited || "") / 1000 || 0;
  if (t.jarvis === "Working") return first ? `started ${sinceText(first)} ago` : "just started";
  if (t.jarvis === "Done" && edited) return `finished ${new Date(edited * 1000).toLocaleDateString([], { weekday: "short" })} ${clockOf(edited)}${first ? ` · ${spanText(edited - first)} of work` : ""}`;
  return edited ? `edited ${ago(edited) === "now" ? "just now" : ago(edited) + " ago"}` : "";
}

function whoCard(t, st, staff) {
  const steps = st?.steps || [];
  const at = steps.findIndex(s => s.ref === t.ref);
  const prev = at > 0 ? steps[at - 1] : null, next = at >= 0 ? steps[at + 1] : null;
  const name = empName(t.employee, staff);
  const nm = s => `the ${empName(s.employee, staff)}`;
  let line = "";
  if (t.jarvis === "Working") line = "Is working on this ticket now";
  else if (t.jarvis === "Queued") line = "Will take this ticket";
  else if (t.jarvis === "Done") line = "Finished this ticket";
  else if (t.jarvis === "Needs me") line = "Is waiting for your answer";
  else if (t.jarvis === "Failed") line = "Could not finish this ticket";
  else line = t.employee ? "Is assigned to this ticket" : "";
  const extra = t.jarvis === "Done" && next ? h("div", { class: "muted small" }, `Handed on to ${nm(next)}: “${next.title}” ${next.ref}`)
    : prev ? h("div", { class: "muted small" }, `Linked after ${nm(prev)}'s ticket ${prev.ref}`) : null;
  return h("section", { class: "card-block who" }, empAvatar(t.employee, staff, "big"),
    h("div", { class: "grow" }, h("b", { class: "wd-ename", text: t.employee ? name : "No employee assigned" }), line ? h("div", { class: "muted", text: line }) : null, extra),
    t.jarvis === "Working" ? h("span", { class: "livebadge" }, h("i", { class: "live" }), "LIVE") : null);
}

function drawTicketPane() {
  const box = document.getElementById("tpane");
  if (!box || !boardOn) return;
  const ref = boardOn.ref;
  if (!ref) { delete box.dataset.sig; box.replaceChildren(h("div", { class: "empty", text: "Pick a ticket." })); return; }
  const data = ticketLog(ref, drawTicketPane, 4000);
  if (!data || data.ticket.ref !== ref) {
    delete box.dataset.sig;
    box.replaceChildren(h("div", { class: "pane-in" }, backLink(boardOn.project), h("p", { class: "empty", text: ticketLogs.get(ref)?.busy === false && ticketLogs.get(ref)?.at && !data ? "Couldn't open this ticket." : "Loading…" })));
    return;
  }
  if (boardOn.editing === ref) { drawTicketForm(box, data); return; }
  const t = data.ticket;
  const st = ticketStory(ref, drawTicketPane);
  const staff = employees ? employees.employees : [];
  const sig = JSON.stringify([data.ticket, data.text, data.log.length, data.log[data.log.length - 1], data.pictures, st, staff.length, boardOn.logOpen]);
  if (box.dataset.sig === sig && box.firstChild) return;
  box.dataset.sig = sig;
  rebuild(box, [h("div", { class: "pane-in" }, ...ticketPaneNodes(data, st, staff))]);
}

const backLink = project => h("a", { class: "wd-back", href: boardLink(project), text: `‹ ${project} board` });

function ticketPaneNodes(data, st, staff) {
  const t = data.ticket;
  const local = data.notion_url !== undefined;
  const again = () => { boards.delete(t.project); ticketLogs.delete(t.ref); loadBoard(t.project); drawTicketPane(); };
  const act = (label, action, cls = "btn", ask = "") => h("button", { class: cls, type: "button", text: label, onclick: async () => {
    if (ask && !confirm(ask)) return;
    if (await ticketAction(t.ref, { action })) again();
  } });
  const working = t.jarvis === "Working", queued = t.jarvis === "Queued", done = t.jarvis === "Done";
  const entries = feedEntries(data.log);
  const step = st?.steps.find(s => s.ref === t.ref);
  const pics = data.pictures?.length ? data.pictures : step?.pictures || [];
  let status = h("span", { class: "chip", text: t.status || "No status" });
  if (local) {
    const names = [...new Set([...(boards.get(t.project)?.columns || []), ...STATUSES, t.status].filter(Boolean))];
    status = h("select", { class: "chip", "aria-label": "Status", onchange: async e => { if (await ticketAction(t.ref, { action: "edit", status: e.target.value })) again(); } },
      ...names.map(name => h("option", { value: name, selected: name === t.status, text: name })));
  }
  const asking = t.jarvis === "Needs me" && t.chat
    ? h("a", { class: "needs-card", href: `#/c/${encodeURIComponent(t.project)}/${encodeURIComponent(t.chat)}/${encodeURIComponent(t.ref)}` },
      h("span", { class: "needs-tag", text: "Waiting for your answer" }),
      h("span", { class: "needs-q", text: t.question || t.note || "Jarvis needs a decision from you." }),
      h("span", { class: "needs-go", text: "Answer in the chat ›" })) : null;
  const rawLog = () => h("details", { class: "log", open: boardOn.logOpen === t.ref, ontoggle: ev => { boardOn.logOpen = ev.target.open ? t.ref : ""; } },
    h("summary", { text: `Full log (${data.log.length})` }),
    ...data.log.map(l => l.line.startsWith("• said: ") ? h("p", { class: "said", text: l.line.slice(8) })
      : h("div", { class: l.line.startsWith("• ") ? "muted small step-line" : "", text: l.line.startsWith("• ") ? "↳ " + cap1(l.line.slice(2).replace(/^running:\s*/i, "")) : l.line })));
  const openLog = () => { boardOn.logOpen = t.ref; drawTicketPane(); setTimeout(() => document.querySelector("#tpane details.log")?.scrollIntoView({ block: "start" }), 0); };
  const nodes = [h("div", { class: "phonebar" }, backLink(t.project), pill(t.jarvis || "")),
    h("div", { class: "crumb deskonly" }, h("a", { href: boardLink(t.project), text: `‹ ${t.project} board` }), " › ", t.ref),
    h("h2", { class: "tp-title", text: t.title || t.ref }),
    h("div", { class: "meta" }, pill(t.jarvis) || status, pill(t.jarvis) ? status : null, h("span", { class: "muted small", text: [t.ref, ticketTimes(data), t.waits && `waits for ${t.waits}`, t.sprint, t.due && `due ${t.due.slice(0, 10)}`].filter(Boolean).join(" · ") })),
    asking, whoCard(t, st, staff)];
  const story = storyCard(st, t.ref, staff);
  if (working) {
    nodes.push(story, h("section", { class: "card-block live-card" },
      h("div", { class: "livehead" }, h("h3", { text: "Live messages" }), h("span", { class: "livebadge" }, h("i", { class: "live" }), "LIVE")),
      h("div", { class: "muted small", text: `${ticketTimes(data)} · ${entries.filter(e => e.said).length} messages` }),
      feedBlock(entries, empName(t.employee, staff), true),
      h("div", { class: "actions" }, h("button", { class: "btn", type: "button", text: "Full log", onclick: openLog }), pauseButton(t.ref, again))));
  } else if (queued) {
    const w = st?.steps.find(s => s.ref === step?.waits_for);
    const need = doneWhen(data.text);
    nodes.push(h("section", { class: "card-block" }, h("h3", { text: "Not started yet" }),
      h("div", { class: "waitline", text: w ? `Waiting for: ${w.title} · ${w.ref}` : t.waits ? `Waiting for: ${t.waits}` : "Next in the queue" }),
      h("p", { class: "muted small", text: "Its messages appear here live when it starts." }),
      h("div", { class: "actions" }, local ? h("button", { class: "btn", type: "button", text: "Edit ticket", onclick: () => { boardOn.editing = t.ref; drawTicketPane(); } }) : null,
        act("Remove from queue", "unqueue"))),
      need ? h("section", { class: "card-block" }, h("div", { class: "slab", text: "What it has to do" }), h("div", { class: "ticket-text md" }, rich(need))) : null, story);
  } else if (done) {
    const result = (step?.summary || t.note || "").replace(/^done:\s*/i, "");
    nodes.push(h("section", { class: "card-block" }, h("div", { class: "slab", text: "Result" }),
      result ? h("div", { class: "result", text: result }) : h("p", { class: "muted", text: "No result text was saved for this ticket." }),
      pics.length ? h("div", { class: "slab", text: "Pictures" }) : null, thumbs(t.ref, pics)), story,
      h("section", { class: "card-block" }, h("div", { class: "slab", text: "Messages while it ran" }),
        h("div", { class: "small" }, `${entries.filter(e => e.said).length} messages · `, h("a", { href: "#", text: "Open full log", onclick: ev => { ev.preventDefault(); openLog(); } }))));
  } else {
    nodes.push(t.jarvis === "Needs me" ? null : t.note ? h("p", { class: "note", text: t.note }) : null, story);
  }
  const mayAct = !working;
  nodes.push(h("div", { class: "actions" },
    queued || working ? null : act("Queue for Jarvis", "queue", "btn primary"),
    mayAct && !queued && t.jarvis && !done ? act("Take off queue", "unqueue") : null,
    CLOSED.test(t.status) || working ? null : act("Mark done", "done"),
    local && !queued ? h("button", { class: "btn", type: "button", text: "Edit", onclick: () => { boardOn.editing = t.ref; drawTicketPane(); } }) : null,
    CLOSED.test(t.status) || working ? null : act("Drop", "drop", "btn", `Drop "${t.title}"?`)));
  nodes.push(data.text ? h("details", { class: "ticket-text-box", open: !working && !queued && !done }, h("summary", { text: "Ticket text" }), h("div", { class: "ticket-text md" }, rich(data.text)))
    : h("p", { class: "muted", text: "This ticket has no text." }));
  if (!working || boardOn.logOpen === t.ref) nodes.push(data.log.length ? rawLog() : null);
  nodes.push(data.notion_url || !local ? h("a", { class: "small", href: data.notion_url || t.url, target: "_blank", rel: "noopener noreferrer", text: "Open the original page" }) : null);
  return nodes;
}

function drawTicketForm(box, data) {
  const t = data.ticket;
  delete box.dataset.sig;
  const title = h("input", { class: "field", value: t.title, "aria-label": "Title", maxlength: "200" });
  const text = h("textarea", { class: "field", rows: "16", "aria-label": "Text" });
  text.value = data.text;
  box.replaceChildren(h("div", { class: "pane-in" }, backLink(t.project), h("form", { class: "ticket-form", onsubmit: async e => {
    e.preventDefault();
    if (await ticketAction(t.ref, { action: "edit", title: title.value, text: text.value })) { boardOn.editing = ""; boards.delete(t.project); ticketLogs.delete(t.ref); loadBoard(t.project); drawTicketPane(); }
  } }, title, text, h("div", { class: "actions" },
    h("button", { class: "btn primary", type: "submit", text: "Save" }),
    h("button", { class: "btn", type: "button", text: "Cancel", onclick: () => { boardOn.editing = ""; drawTicketPane(); } })))));
}

// Pause a running ticket: its worker stops but the session is kept, so queueing it again continues it (ticket 2cb82670)
function pauseButton(ref, after) {
  return h("button", { class: "btn", type: "button", text: "Pause", onclick: async () => {
    if (!confirm("Pause this worker? Queue the ticket again to continue where it stopped.")) return;
    if (await ticketAction(ref, { action: "pause" })) { toast("Paused. Queue it again to continue."); after(); }
  } });
}

async function ticketAction(ref, json) {
  try {
    await api(`/api/tickets/${encodeURIComponent(ref)}`, { method: "POST", json });
    return true;
  } catch (e) {
    if (e.status !== 401 || session) toast(e.message);
    return false;
  }
}

// --- the Mac, remotely (ticket 436ccc83) -----------------------------------------------------

const MAC_KEYS = [["Return", "return"], ["Esc", "esc"], ["Tab", "tab"], ["⌫", "delete"], ["Space", "space"],
  ["⌘Tab", "cmd+tab"], ["←", "left"], ["→", "right"], ["↑", "up"], ["↓", "down"]];

let macSocket = null;      // the live view (ticket 18cf9c7b): frames in, mouse and keys out, one connection

function macInput(json) {
  if (macSocket?.readyState === WebSocket.OPEN) return macSocket.send(JSON.stringify(json));
  api("/api/mac/input", { method: "POST", json }).catch(e => { if (e.status !== 401 || session) toast(e.message); });
}

function showMac() {
  open = null;
  const status = h("div", { class: "sub", id: "mac-sub", text: "Connecting…" });
  const pic = h("img", { class: "mac-screen", alt: "The Mac's screen", draggable: "false" });
  const pointer = h("div", { class: "mac-cursor hide", "aria-hidden": "true" });
  pointer.innerHTML = '<svg viewBox="0 0 14 21"><path d="M1 1v16l4-4 3 7 3-1.4-3-6.8h5.5z" fill="#fff" stroke="#000" stroke-width="1.3" stroke-linejoin="round"/></svg>';
  const wrap = h("div", { class: "mac-wrap" }, pic, pointer);
  const view = { size: null, cursor: null };
  let right = false;
  const rightBtn = h("button", { class: "btn small", text: "Right-click: off", "aria-pressed": "false", onclick: () => {
    right = !right;
    rightBtn.textContent = `Right-click: ${right ? "on" : "off"}`;
    rightBtn.setAttribute("aria-pressed", String(right));
    rightBtn.classList.toggle("primary", right);
  } });
  const point = e => {
    const box = pic.getBoundingClientRect();
    const x = Math.round((e.clientX - box.left) / box.width * view.size.w);
    const y = Math.round((e.clientY - box.top) / box.height * view.size.h);
    return { x: Math.max(0, Math.min(view.size.w, x)), y: Math.max(0, Math.min(view.size.h, y)) };
  };

  // press and move = drag with the button held (selecting text, moving windows); press and let go = click
  let press = null;          // {start, at, dragging, id}
  let pending = null;        // a click waits a moment: a second one makes it a double-click
  let lastMove = 0;
  pic.addEventListener("pointerdown", e => {
    if (!view.size || e.button !== 0) return;
    e.preventDefault();
    pic.setPointerCapture(e.pointerId);
    press = { start: point(e), at: point(e), dragging: false, x: e.clientX, y: e.clientY };
  });
  pic.addEventListener("pointermove", e => {
    if (!view.size) return;
    const now = performance.now();
    if (!press) {            // hovering with a real mouse moves the Mac's pointer too
      if (e.pointerType === "mouse" && now - lastMove > 60) { lastMove = now; macInput({ action: "move", ...point(e) }); }
      return;
    }
    if (!press.dragging && Math.hypot(e.clientX - press.x, e.clientY - press.y) < 6) return;
    if (!press.dragging) {
      press.dragging = true;
      macInput({ action: "down", ...press.start });
    }
    press.at = point(e);
    if (now - lastMove > 30) { lastMove = now; macInput({ action: "drag", ...press.at }); }
  });
  const release = e => {
    if (!press) return;
    const was = press;
    press = null;
    if (was.dragging) return macInput({ action: "up", ...(e.type === "pointercancel" ? was.at : point(e)) });
    const at = was.start;
    if (right) return macInput({ action: "click", ...at, right: true });
    if (pending) {
      clearTimeout(pending);
      pending = null;
      return macInput({ action: "click", ...at, double: true });
    }
    pending = setTimeout(() => { pending = null; macInput({ action: "click", ...at }); }, 260);
  };
  pic.addEventListener("pointerup", release);
  pic.addEventListener("pointercancel", release);
  pic.addEventListener("contextmenu", e => {
    e.preventDefault();
    press = null;
    if (view.size) macInput({ action: "click", ...point(e), right: true });
  });
  let wheel = 0;
  let wheelTimer = null;
  pic.addEventListener("wheel", e => {
    e.preventDefault();
    if (!view.size) return;
    wheel += e.deltaY;
    const at = point(e);
    wheelTimer ??= setTimeout(() => {
      wheelTimer = null;
      const dy = Math.round(-wheel / 40);
      wheel = 0;
      if (dy) macInput({ action: "scroll", dy: Math.max(-100, Math.min(100, dy)), ...at });
    }, 60);
  }, { passive: false });
  const words = h("input", { class: "field", placeholder: "Type on the Mac", "aria-label": "Text to type on the Mac", maxlength: "5000" });
  const typeIt = () => {
    if (!words.value) return;
    macInput({ action: "type", text: words.value });
    words.value = "";
  };
  words.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); typeIt(); } });
  const scrollBy = dy => macInput({ action: "scroll", dy });
  document.getElementById("main").replaceChildren(
    h("header", { class: "top" },
      h("button", { class: "back", "aria-label": "Back", text: "‹", onclick: () => { location.hash = "#/"; } }),
      h("div", { class: "grow" }, h("h2", { text: "Mac" }), status),
      h("button", { class: "btn small", text: "🔒 Lock", title: "Lock the Mac", onclick: () => {   // ticket f6ba4d69
        if (confirm("Lock the Mac? You may not be able to unlock it from here: macOS can refuse typed keys on its lock screen.")) {
          macInput({ action: "key", key: "ctrl+cmd+q" });
        }
      } }),
      h("button", { class: "btn small", text: "Wake screen", onclick: () => macInput({ action: "wake" }) })),
    h("div", { class: "mac-view", id: "mac-view" }, wrap),
    h("div", { class: "mac-bar" },
      h("div", { class: "mac-type" }, words, h("button", { class: "btn primary small", text: "Type", onclick: typeIt })),
      h("div", { class: "mac-keys" }, rightBtn,
        h("button", { class: "btn small", text: "Scroll up", onclick: () => scrollBy(8) }),
        h("button", { class: "btn small", text: "Scroll down", onclick: () => scrollBy(-8) }),
        ...MAC_KEYS.map(([label, key]) => h("button", { class: "btn small", text: label, onclick: () => macInput({ action: "key", key }) })))));
  macLive(pic, pointer, status, view);
}

/** The live socket while this page shows: frames as fast as they're drawn, reconnecting if it drops. */
function macLive(pic, pointer, status, view) {
  let shown = null;
  let tries = 0;
  const placeCursor = () => {
    if (!view.size || !view.cursor) return;
    pointer.classList.remove("hide");
    pointer.style.left = `${view.cursor.x / view.size.w * 100}%`;
    pointer.style.top = `${view.cursor.y / view.size.h * 100}%`;
  };
  const connect = () => {
    if (!pic.isConnected || !session) return;
    const width = Math.min(1600, Math.max(800, (pic.parentElement.clientWidth || 1000) * (window.devicePixelRatio || 1))) | 0;
    const ws = new WebSocket(`${location.origin.replace(/^http/, "ws")}/api/mac/live?token=${encodeURIComponent(session)}&w=${width}&q=0.5`);
    ws.binaryType = "arraybuffer";
    macSocket = ws;
    ws.onopen = () => { tries = 0; status.textContent = "Live. Click, or press and move to drag."; };
    ws.onmessage = e => {
      if (typeof e.data === "string") {
        const msg = JSON.parse(e.data);
        if (msg.t === "cursor") { view.cursor = { x: msg.cx, y: msg.cy }; placeCursor(); }
        else if (msg.t === "error") status.textContent = msg.error;
        return;
      }
      const bytes = new Uint8Array(e.data);
      const n = new DataView(e.data).getUint32(0);
      const meta = JSON.parse(new TextDecoder().decode(bytes.subarray(4, 4 + n)));
      const url = URL.createObjectURL(new Blob([bytes.subarray(4 + n)], { type: "image/jpeg" }));
      pic.onload = () => {
        if (shown) URL.revokeObjectURL(shown);
        shown = url;
        if (ws.readyState === WebSocket.OPEN) ws.send('{"t":"ack"}');      // ready for the next one
      };
      pic.src = url;
      view.size = { w: meta.w, h: meta.h };
      view.cursor = { x: meta.cx, y: meta.cy };
      placeCursor();
    };
    ws.onclose = e => {
      if (macSocket === ws) macSocket = null;
      if (!pic.isConnected) return;
      if (e.code === 4401 || e.code === 4403) { status.textContent = "Log in with a Telegram code to control the Mac."; return; }
      status.textContent = "Reconnecting…";
      setTimeout(connect, Math.min(8000, 500 * 2 ** tries++));
    };
  };
  connect();
  const watch = setInterval(() => {            // left the page: close the socket, stop the frames
    if (pic.isConnected) return;
    clearInterval(watch);
    macSocket?.close();
    macSocket = null;
    if (shown) URL.revokeObjectURL(shown);
  }, 500);
}

const cap1 = t => t.charAt(0).toUpperCase() + t.slice(1);
// --- shared by the Employees page and the project board: pictures, the live feed, the story of a piece of work ---
// (ticket c66eff13; the design is ticket 2fae375e)

function shot(ref, name) {
  const key = `shot:${ref}/${name}`;
  if (!images.has(key)) {
    const url = request(`/api/shots/${encodeURIComponent(ref)}/${encodeURIComponent(name)}`).then(async res => {
      if (!res.ok) throw new ApiError("no picture", res.status);
      return URL.createObjectURL(await res.blob());
    });
    url.catch(() => images.delete(key));
    images.set(key, url);
  }
  return images.get(key);
}

function thumbs(ref, pics, max = 3) {
  if (!pics?.length) return null;
  const urls = pics.map(p => shot(ref, p.name));
  const tile = (p, i) => {
    const img = h("img", { alt: p.label || p.name, loading: "lazy" });
    urls[i].then(u => { img.src = u; }, () => {});
    return h("button", { class: "thumb", type: "button", "aria-label": `Open picture: ${p.label || p.name}`, onclick: () => slideshow(urls, i) },
      img, h("span", { class: "cap", text: p.label || p.name }));
  };
  const more = pics.length - max;
  return h("div", { class: "thumbs" }, ...pics.slice(0, max).map(tile),
    more > 0 ? h("button", { class: "thumb more", type: "button", "aria-label": `${more} more pictures`, text: `+${more}`, onclick: () => slideshow(urls, max) }) : null);
}

const clockOf = ts => ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
function spanText(sec) {
  if (!sec || sec < 0) return "";
  if (sec < 90) return "1 min";
  if (sec < 3600) return `${Math.round(sec / 60)} min`;
  if (sec < 86400) return `${Math.round(sec / 3600)} h`;
  return `${Math.round(sec / 86400)} d`;
}
const sinceText = ts => ts ? (ago(ts) === "now" ? "just now" : spanText(Date.now() / 1000 - ts)) : "";

// A ticket's log, fetched once and refreshed; `redraw` runs after each answer.
const ticketLogs = new Map();      // ref -> { data, at, busy }
function ticketLog(ref, redraw, maxAge = 5000) {
  let c = ticketLogs.get(ref);
  if (!c) ticketLogs.set(ref, c = { data: null, at: 0, busy: false });
  if (!c.busy && Date.now() - c.at > maxAge) {
    c.busy = true;
    api(`/api/tickets/${encodeURIComponent(ref)}`).then(d => { c.data = d; }, () => {})
      .finally(() => { c.busy = false; c.at = Date.now(); redraw(); });
  }
  return c.data;
}

// The story of the piece of work a ticket belongs to (core/story.py); null when it stands alone.
const stories = new Map();         // ref -> { data, at, busy }
function ticketStory(ref, redraw, maxAge = 15000) {
  let c = stories.get(ref);
  if (!c) stories.set(ref, c = { data: undefined, at: 0, busy: false });
  if (!c.busy && Date.now() - c.at > maxAge) {
    c.busy = true;
    api(`/api/story/${encodeURIComponent(ref)}`).then(d => { c.data = d.story || null; }, () => {})
      .finally(() => { c.busy = false; c.at = Date.now(); redraw(); });
  }
  return c.data;
}

/** The employee's own sentences with their steps as dashed lines under, newest at the bottom with a green outline. */
function feedEntries(log) {
  return (log || []).filter(l => l.line.startsWith("• ")).slice(-40).map(l => l.line.startsWith("• said: ")
    ? { at: l.at, said: l.line.slice(8) } : { at: l.at, step: cap1(l.line.slice(2).replace(/^running:\s*/i, "")) });
}

function feedBlock(entries, name, live) {
  const last = entries.length - 1;
  return h("div", { class: "feed", role: "log", "aria-live": "off", tabindex: "0" },
    ...(entries.length ? entries.map((e, i) => h("div", { class: "fe" },
      h("span", { class: "ft", text: clockOf(e.at) }, i === last && live ? h("small", { text: "now" }) : null),
      e.said ? h("div", { class: `fb${i === last && live ? " newest" : ""}`, text: e.said }) : h("div", { class: "fs", text: "› " + e.step })))
      : [h("p", { class: "muted small", text: live ? "No messages yet." : "No messages were saved for this ticket." })]),
    live && entries.length ? h("div", { class: "writing", text: `${name} is writing…` }) : null);
}

/** Put a freshly built panel in `box` without the refresh moving the reader: the page and the feed keep their scroll,
 *  and the feed follows the newest message unless the reader scrolled up. */
function rebuild(box, nodes) {
  const f = box.querySelector(".feed");
  const was = f ? { top: f.scrollTop, end: f.scrollHeight - f.scrollTop - f.clientHeight < 40 } : null;
  const top = box.scrollTop, win = window.scrollY;
  box.replaceChildren(...nodes.filter(Boolean));
  const n = box.querySelector(".feed");
  if (n) n.scrollTop = !was || was.end ? n.scrollHeight : was.top;
  if (box.scrollTop !== top) box.scrollTop = top;
  if (window.scrollY !== win) window.scrollTo(0, win);
}

function stepState(s) {
  if (s.jarvis === "Done") return ["done", "done"];
  if (s.jarvis === "Working") return ["working", "working now"];
  if (s.jarvis === "Queued") return ["queued", "queued"];
  if (s.jarvis === "Needs me") return ["other", "needs you"];
  if (s.jarvis === "Failed") return ["other", "failed"];
  return ["other", /^(dropped|cancel)/i.test(s.status || "") ? "dropped" : "not started"];
}

/** "Story of this work": who worked on it in order, what each produced, what was decided (Revisions 4 and 5). */
function storyCard(st, cur, staff, tag = true) {
  if (!st || st.steps.length < 2) return null;
  const steps = st.steps;
  const nameOf = s => empName(s.employee, staff);
  const lastDone = steps.map(s => s.jarvis).lastIndexOf("Done");
  const collapse = steps.length >= 3;
  const chips = [];
  steps.forEach((s, i) => {
    const [cls, word] = stepState(s);
    if (i) chips.push(h("span", { class: "arrow", text: "→", "aria-hidden": "true" }));
    chips.push(h("span", { class: `chip-step ${cls}` }, empAvatar(s.employee, staff, "tiny"), h("b", { text: nameOf(s) }),
      h("span", { text: cls === "done" ? "✓ done" : word })));
  });
  const stepEl = (s, i) => {
    const [cls, word] = stepState(s);
    const dur = s.started && s.finished ? spanText(s.finished - s.started) : "";
    const pillText = cls === "done" ? `Done${dur ? ` · ${dur}` : ""}` : cls === "working" ? `Working now${s.started ? ` · ${sinceText(s.started)}` : ""}` : cap1(word);
    const open = !collapse || i === lastDone || s.ref === cur;
    const mark = h("span", { class: `mk ${cls}`, text: cls === "done" ? "✓" : cls === "working" ? "" : String(i + 1) });
    const head = h("span", { class: "sh" }, h("b", { text: `${i + 1} · ${nameOf(s)}` }), h("span", { class: `spill ${cls}`, text: pillText }),
      tag && s.ref === cur ? h("span", { class: "thisticket", text: "this ticket" }) : null);
    const link = h("a", { class: "slink", href: ticketLink(s.project, s.ref) }, `“${s.title}” · ${s.ref}`);
    const body = [link];
    if (cls === "done") {
      if (s.pictures.length) body.push(h("div", { class: "slab", text: "What it produced" }), thumbs(s.ref, s.pictures));
      if (s.summary) body.push(h("div", { class: "ssum", text: s.summary }));
      else if (!s.pictures.length) body.push(h("div", { class: "muted small", text: "No result text was saved for this ticket." }));
    } else if (cls === "working" && i > 0 && steps[i - 1].jarvis === "Done") {
      body.push(h("div", { class: "swhy" }, h("b", { text: "Builds on: " }), `the finished work of the ${nameOf(steps[i - 1])} above.`));
    } else if (cls === "queued") {
      const w = steps.find(x => x.ref === s.waits_for);
      body.push(h("div", { class: "muted small", text: w ? `Starts when the ${nameOf(w)} is done.` : "Next in the queue." }));
    }
    if (s.decisions.length) body.push(h("div", { class: "slab", text: "What was decided" }),
      ...s.decisions.map(d => h("div", { class: "dec" }, d.at ? h("span", { class: "dt", text: clockOf(d.at) }) : null,
        h("span", { class: "dx" }, h("i", { class: "dot" }), d.kind === "answered" ? "Sanjar answered: " : "Sanjar added: ", d.text))));
    return h("details", { class: "step", open }, h("summary", {}, mark, head), h("div", { class: "sbody" }, ...body));
  };
  return h("section", { class: "card-block story", "data-story": "1" },
    h("h3", { text: "Story of this work" }),
    h("div", { class: "muted small", text: `One piece of work · ${steps.length} linked tickets · ${steps.map(nameOf).join(" → ")}` }),
    h("div", { class: "chain" }, ...chips),
    h("div", { class: "steps" }, ...steps.map(stepEl)));
}

// --- the Employees page -----------------------------------------------------------------------
// Left: everyone in one list (working first, with the task), found by name or by project. Right: the selected employee
// only: the selection is the one thing the URL holds (#/workers/@id), and the panel is drawn from that id alone.
const workerSteps = ticketLogs;
let workerOpen = "";
let drawnWorker = null;
let usageShown = false;
const emp = { mode: store.get("jarvis.emp.mode") === "project" ? "project" : "employee", find: "", tab: "now", gave: false };

const WICON = {
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  check: '<path d="M5 12l5 5 9-10"/>',
  chev: '<path d="M6 9l6 6 6-6"/>',
  ext: '<path d="M9 6l6 6-6 6"/>',
};
function wIcon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "ico");
  svg.setAttribute("aria-hidden", "true");
  svg.innerHTML = WICON[name];
  return svg;
}

function showWorkers() {
  open = null;
  workerOpen = parseRoute().worker || "";
  const rootTop = h("header", { class: "top bar" },
    h("a", { class: "backhome", href: "#/", text: "‹ Jarvis" }), h("span", { class: "sep", text: "|" }),
    h("div", { class: "grow" }, h("h2", { text: "Employees" }), h("div", { class: "sub", id: "workers-sub" })),
    h("div", { class: "usage-anchor" },
      h("div", { class: "usage-chips", id: "usage-chips" }),
      h("div", { class: "usage-more hide", id: "usage-more" })));
  document.getElementById("main").replaceChildren(rootTop,
    h("div", { class: "wsplit", id: "workers", "data-open": workerOpen ? "1" : "" },
      h("div", { class: "wlist", id: "wlist" }), h("div", { class: "wdetail", id: "wdetail" })));
  drawWorkers();
  pollWorkers();
}

function leftChip(name, left) {
  const pct = left == null ? null : Math.min(100, Math.max(0, Math.round(left * 100)));
  return h("span", { class: "uchip" }, h("b", { text: name }),
    h("span", { class: "ubar" }, h("i", { class: pct != null && pct <= 20 ? "low" : "", style: `width:${pct || 0}%` })),
    h("span", { text: pct == null ? "–" : `${pct}%` }));
}

function stageText(w) {
  const st = w.stage || {};
  return st.round ? `Round ${st.round} of ${st.rounds}${st.phase ? ` · ${st.phase}` : ""}` : "";
}

function stageDots(w) {
  const st = w.stage || {};
  if (!st.round) return null;
  return h("div", { class: "dots" }, ...Array.from({ length: st.rounds }, (_, i) =>
    h("i", { class: i < st.round - 1 ? "d" : i === st.round - 1 ? "n" : "" })));
}

function runningFor(w) {
  const t = ago(w.started);
  return !t ? "" : t === "now" ? "just now" : `${t} running`;
}

// Redraws replace whole blocks; put every scroll position back so reading isn't interrupted by the refresh.
function drawWorkers() {
  if (!document.getElementById("workers")) return;
  const keep = ["wlist", "wdetail", "workers"].map(id => document.getElementById(id));
  const tops = keep.map(el => el ? el.scrollTop : 0);
  const winTop = window.scrollY;
  const same = drawnWorker === workerOpen;      // opening another employee starts at the top
  drawnWorker = workerOpen;
  drawWorkersNow();
  if (!same) return;
  keep.forEach((el, i) => { if (el && el.scrollTop !== tops[i]) el.scrollTop = tops[i]; });
  if (window.scrollY !== winTop) window.scrollTo(0, winTop);
}

const busyOf = e => e.state === "busy" && e.ticket;
/** Every running ticket of one employee, first started first: one employee can run several at once. */
const runsOf = (e, items) => (items || []).filter(w => w.employee === e.id).sort((a, b) => (a.started || 0) - (b.started || 0));
const jobOf = (e, items) => (items || []).find(w => w.ref === e.ticket);
const taskOf = (e, items, ref) => { const j = (items || []).find(w => w.ref === (ref || e.ticket)); return (j && (j.plain_title || j.title)) || (!ref || ref === e.ticket ? e.title || e.ticket : ref); };
/** The ticket the panel shows as the main one: the ticket opened from a "By project" row (#/workers/<ref>) if this employee runs it, else their first. */
const focusRef = (e, items) => (workerOpen && !workerOpen.startsWith("@") && runsOf(e, items).some(w => w.ref === workerOpen)) ? workerOpen : e.ticket;
const empHistory = new Map();      // id -> { data, at, busy }
const empProfiles = new Map();     // id -> { data, at, busy, err }

function loadOnce(map, id, url, ttl) {
  let c = map.get(id);
  if (!c) map.set(id, c = { data: null, at: 0, busy: false, err: "" });
  if (c.busy || Date.now() - c.at < ttl) return c;
  c.busy = true;
  api(url).then(d => { c.data = d; c.err = ""; }, e => { c.err = e.message || "error"; })
    .finally(() => { c.busy = false; c.at = Date.now(); drawWorkers(); });
  return c;
}

/** Who is selected: from the URL (#/workers/@id, or a ticket ref meaning that ticket's employee), else the first working one. */
function selectedEmployee(sorted, items) {
  if (workerOpen.startsWith("@")) return sorted.find(e => e.id === workerOpen.slice(1)) || null;
  if (workerOpen) {
    const j = items.find(w => w.ref === workerOpen);
    return sorted.find(e => e.id === (j?.employee || "")) || null;
  }
  return sorted[0] || null;
}

function drawWorkersNow() {
  const list = document.getElementById("wlist");
  if (!list || !workers) return;
  const n = workers.count;
  const staff = employees ? employees.employees : [];
  const items = workers.workers || [];
  const idle = staff.filter(e => !busyOf(e)).length;
  // same number as the sidebar: running tickets (an employee can have several), not employees
  document.getElementById("workers-sub").textContent = staff.length ? `${n} running · ${idle} idle` : (n ? `${n} running` : "Nobody is working");
  drawUsage();
  const sorted = [...staff].sort((x, y) => (busyOf(y) ? 1 : 0) - (busyOf(x) ? 1 : 0) || String(x.name || x.id).localeCompare(String(y.name || y.id)));
  const sel = selectedEmployee(sorted, items);
  document.getElementById("workers").dataset.open = workerOpen ? "1" : "";
  drawRoster(list, sorted, sel, items, staff);
  drawEmployeePane(sel, sorted, items, staff);
}

function drawRoster(list, sorted, sel, items, staff) {
  const words = emp.find.toLowerCase().split(/\s+/).filter(Boolean);
  const match = (...text) => words.every(w => text.join(" ").toLowerCase().includes(w));
  const row = (e, task, job) => {
    const busy = busyOf(e);
    // by project a row is one ticket: only that ticket's row is selected, and the address names the ticket
    const on = sel && e.id === sel.id && (!job || job.ref === focusRef(sel, items));
    return h("a", { class: `wrow erow${on ? " on" : ""}${busy ? " work" : " idle"}`, href: job ? `#/workers/${encodeURIComponent(job.ref)}` : `#/workers/@${encodeURIComponent(e.id)}`, "data-emp": e.id,
        ...(job ? { "data-ref": job.ref } : {}), "aria-current": on ? "true" : "false" },
      h("span", { class: "avwrap" }, empAvatar(e.id, staff), h("i", { class: "edot" })),
      h("span", { class: "grow" },
        h("b", { class: "ename", text: e.name || e.id }),
        busy ? h("span", { class: "etask on", text: task || taskOf(e, items) }) : h("span", { class: "etask", text: "Idle" }),
        ...(busy && !job ? runsOf(e, items).filter(w => w.ref !== e.ticket).map(w => h("span", { class: "etask on also", "data-ref": w.ref, text: `${w.plain_title || w.title} · ${w.project}` })) : [])));
  };
  const nodes = [];
  nodes.push(h("div", { class: "seg modes", role: "group", "aria-label": "Group the list" },
    ...[["employee", "By employee"], ["project", "By project"]].map(([key, label]) => h("button", { type: "button", class: key === emp.mode ? "on" : "", text: label,
      "aria-pressed": String(key === emp.mode), onclick: () => { emp.mode = key; store.set("jarvis.emp.mode", key); drawWorkers(); } }))));
  const find = h("input", { class: "field efind", type: "search", placeholder: emp.mode === "project" ? "Find a project or task" : "Find an employee",
    "aria-label": emp.mode === "project" ? "Find a project or task" : "Find an employee", value: emp.find,
    oninput: ev => { emp.find = ev.target.value; drawWorkers(); const f = document.querySelector(".efind"); f?.focus(); f?.setSelectionRange(emp.find.length, emp.find.length); } });
  nodes.push(find);
  if (emp.mode === "project") {
    // one row per running ticket under its own project (not per employee), so a second ticket of the same employee isn't lost
    const runs = items.map(w => ({ w, e: sorted.find(e => e.id === w.employee) })).filter(r => r.e);
    const names = [...new Set(runs.map(r => r.w.project))].filter(p => p && p !== GENERAL);
    const groups = names.map(p => ({ p, rows: runs.filter(r => r.w.project === p) }))
      .filter(g => match(g.p, ...g.rows.map(r => r.w.plain_title || r.w.title)))
      .sort((a, b) => b.rows.length - a.rows.length || a.p.localeCompare(b.p));
    for (const g of groups) {
      nodes.push(h("div", { class: "phead", "data-project": g.p },
        h("i", { class: "psq", style: `background:${avatarColor(g.p)}` }), h("b", { text: g.p }), h("span", { class: "muted small", text: `${g.rows.length} running` })));
      if (g.rows.length) nodes.push(...g.rows.map(r => row(r.e, r.w.plain_title || r.w.title, r.w)));
      else nodes.push(h("div", { class: "pnone muted small" }, "Nobody working · ", h("a", { href: projectLink(g.p), text: "open project" })));
    }
    if (!groups.length) nodes.push(h("p", { class: "muted wnote", text: names.length ? "No project or task matches that." : "No project is running right now." }));
  } else {
    const shown = sorted.filter(e => match(e.name || e.id, e.job || "", e.id));
    const work = shown.filter(busyOf), idle = shown.filter(e => !busyOf(e));
    if (work.length) nodes.push(h("div", { class: "wsect", text: `Working now · ${work.length}` }), ...work.map(e => row(e)));
    if (idle.length) nodes.push(h("div", { class: "wsect", text: `Idle · ${idle.length}` }), ...idle.map(e => row(e)));
    if (!shown.length) nodes.push(h("p", { class: "muted wnote", text: staff.length ? "No employee matches that." : "Loading…" }));
  }
  const loose = items.filter(w => !w.employee || !staff.some(e => e.id === w.employee));
  if (loose.length) nodes.push(h("div", { class: "wsect", text: "Tasks with no employee" }), ...loose.map(w =>
    h("a", { class: "wrow", href: ticketLink(w.project, w.ref) }, h("span", { class: "grow" },
      h("span", { class: "etask on", text: w.plain_title || w.title }), h("span", { class: "muted small", text: w.project })))));
  const note = workers.error || (workers.waiting ? `Next in line: ${workers.waiting}` : "");
  if (note) nodes.push(h("p", { class: "muted wnote", text: note }));
  const keepFind = document.activeElement?.classList?.contains("efind");
  const top = list.scrollTop;
  list.replaceChildren(...nodes);
  list.scrollTop = top;
  if (keepFind) { const f = list.querySelector(".efind"); f?.focus(); f?.setSelectionRange(emp.find.length, emp.find.length); }
}

function drawEmployeePane(sel, sorted, items, staff) {
  const box = document.getElementById("wdetail");
  if (!box) return;
  if (!sel) {
    box.replaceChildren(h("div", { class: "pane-in" }, h("a", { class: "wd-back", href: "#/workers", text: "‹ Employees" }),
      h("p", { class: "empty", text: staff.length ? "No such employee." : "Loading…" })));
    return;
  }
  const busy = busyOf(sel);
  const tref = busy ? focusRef(sel, items) : "";
  const job = busy ? (items.find(w => w.ref === tref) || null) : null;
  const pos = sorted.findIndex(e => e.id === sel.id);
  const to = i => `#/workers/@${encodeURIComponent(sorted[(i + sorted.length) % sorted.length].id)}`;
  const log = busy ? ticketLog(tref, drawWorkers, 5000) : null;
  const story = busy ? ticketStory(tref, drawWorkers) : undefined;
  const hist = loadOnce(empHistory, sel.id, `/api/employees/${encodeURIComponent(sel.id)}/history`, 30000);
  const prof = emp.tab === "skills" || emp.tab === "memory" ? loadOnce(empProfiles, sel.id, `/api/employees/${encodeURIComponent(sel.id)}`, 60000) : null;
  const tab = ["now", "skills", "memory", "history"].includes(emp.tab) ? emp.tab : "now";
  const sig = JSON.stringify([sel, job, tab, log?.log?.length, log?.log?.[log.log.length - 1], story, hist.data, prof && [prof.data, prof.err], pos, sorted.length, emp.gave, items.map(w => w.ref + w.employee), tref, busy && sinceText(sel.started)]);
  if (box.dataset.sig === sig && box.firstChild) return;
  box.dataset.sig = sig;
  const phone = h("div", { class: "phonebar" },
    h("a", { class: "wd-back", href: "#/workers", text: "‹ Employees" }),
    h("span", { class: "muted small", text: `${pos + 1} of ${sorted.length}` }),
    h("a", { class: "navbtn", href: to(pos - 1), "aria-label": "Previous employee", text: "‹" }),
    h("a", { class: "navbtn", href: to(pos + 1), "aria-label": "Next employee", text: "›" }));
  const crumb = busy ? h("div", { class: "crumb" }, h("a", { href: "#/workers", text: `‹ ${job?.project || sel.project}`, onclick: ev => {
      emp.mode = "project"; store.set("jarvis.emp.mode", "project");
      if (matchMedia("(max-width: 760px)").matches) { ev.preventDefault(); location.hash = "#/workers"; }
      setTimeout(() => { drawWorkers(); document.querySelector(`.phead[data-project="${CSS.escape(job?.project || sel.project)}"]`)?.scrollIntoView({ block: "start" }); }, 0);
    } }), " › ", taskOf(sel, items, tref)) : null;
  const header = h("div", { class: "wd-emp" }, empAvatar(sel.id, staff, "big"),
    h("div", { class: "wd-etext" }, busy ? h("h2", { class: "wd-work", text: taskOf(sel, items, tref) }) : null, h("b", { class: "wd-ename", text: sel.name || sel.id }), h("div", { class: "muted", text: sel.job || "" }),
      h("span", { class: `tag emp-state ${busy ? "ok" : "idle"}`, text: busy ? `Working · ${sinceText(sel.started) || "just started"}` : "Idle" })));
  const tabs = h("div", { class: "tabs", role: "tablist" }, ...[["now", "Now"], ["skills", "Instructions & skills"], ["memory", "Memory"], ["history", "History"]].map(([key, label]) =>
    h("button", { type: "button", role: "tab", class: key === tab ? "on" : "", "aria-selected": String(key === tab), text: label,
      onclick: () => { emp.tab = key; drawWorkers(); } })));
  let content;
  if (tab === "now") content = nowTab(sel, busy, job, log, story, hist, items, staff, tref);
  else if (tab === "history") content = historyTab(hist, sel);
  else content = profileTab(prof, tab);
  rebuild(box, [h("div", { class: "pane-in" }, phone, crumb, header, tabs, ...content)]);
}

function nowTab(sel, busy, job, log, story, hist, items, staff, tref) {
  const queued = (hist.data?.tickets || []).filter(t => t.jarvis === "Queued");
  const queuedCard = queued.length ? h("section", { class: "card-block" }, h("div", { class: "slab", text: `Also queued · ${queued.length}` }),
    ...queued.slice(0, 5).map(t => h("a", { class: "qrow", href: ticketLink(t.project, t.ref) }, h("span", { text: t.title }), h("span", { class: "muted", text: "waiting" })))) : null;
  if (!busy) {
    const done = (hist.data?.tickets || []).filter(t => t.jarvis === "Done");
    const recent = (hist.data?.tickets || []).filter(t => t.jarvis !== "Queued").slice(0, 5);
    return [h("section", { class: "card-block idle-card" },
        h("h3", { text: "Idle" }), h("p", { class: "muted", text: `${sel.name || sel.id} is not working on anything right now.` }),
        done[0] ? h("div", { class: "small" }, h("span", { class: "muted", text: "Last finished: " }), h("a", { href: ticketLink(done[0].project, done[0].ref), text: done[0].title })) : null,
        h("div", { class: "actions" }, h("button", { class: "btn primary", type: "button", text: emp.gave ? "Close" : "Give a task", onclick: () => { emp.gave = !emp.gave; drawWorkers(); } })),
        emp.gave ? giveTask(sel) : null),
      queuedCard,
      recent.length ? h("section", { class: "card-block" }, h("div", { class: "slab", text: "Recent" }), ...recent.map(histRow)) : null];
  }
  const data = log;
  const entries = feedEntries(data?.log);
  const w = job || { ref: tref, project: sel.project };
  const project = w.project || sel.project, started = w.started || sel.started;
  return [storyCard(story, tref, staff, false),
    h("section", { class: "card-block live-card" },
      h("div", { class: "livehead" }, h("span", { class: "muted small" }, h("a", { href: projectLink(project), text: project }), ` › ticket ${tref}`),
        h("span", { class: "livebadge" }, h("i", { class: "live" }), "LIVE")),
      h("h3", { text: taskOf(sel, items, tref) }),
      h("div", { class: "muted small", text: `started ${sinceText(started) || "just now"}${started ? " ago" : ""} · ${entries.filter(e => e.said).length} messages${stageText(w) ? ` · ${stageText(w)}` : ""}` }),
      feedBlock(entries, sel.name || sel.id, true),
      h("div", { class: "actions" },
        h("a", { class: "btn primary", href: ticketLink(project, tref), text: "Open ticket" }),
        h("a", { class: "btn", href: `${ticketLink(project, tref)}`, text: "Full log" }),
        pauseButton(tref, () => pollWorkers()))),
    alsoCard(sel, items, tref),
    queuedCard];
}

/** The employee's other running tickets (the panel's main card shows only the first). */
function alsoCard(sel, items, tref) {
  const more = runsOf(sel, items).filter(w => w.ref !== tref);
  return more.length ? h("section", { class: "card-block also-card" }, h("div", { class: "slab", text: `Also running · ${more.length}` }),
    ...more.map(w => h("a", { class: "qrow", href: ticketLink(w.project, w.ref) }, h("span", {}, h("b", { text: w.plain_title || w.title }), h("span", { class: "muted small", text: ` · ${w.project}` })),
      h("span", { class: "muted small", text: runningFor(w) })))) : null;
}

function giveTask(sel) {
  const names = projects.map(p => p.name).filter(p => p && p !== GENERAL);
  const proj = h("select", { class: "field", "aria-label": "Project" }, ...names.map(p => h("option", { value: p, selected: p === sel.project, text: p })));
  const title = h("input", { class: "field", placeholder: "Title", "aria-label": "Title", maxlength: "200" });
  const text = h("textarea", { class: "field", rows: "3", placeholder: "What should be done", "aria-label": "What should be done" });
  return h("form", { class: "ticket-form", onsubmit: async ev => {
    ev.preventDefault();
    if (!title.value.trim()) { title.focus(); return; }
    try {
      const { ticket } = await api("/api/board", { method: "POST", json: { project: proj.value, title: title.value, text: text.value, queue: true, employee: sel.id } });
      emp.gave = false; empHistory.delete(sel.id);
      toast(`Queued for ${sel.name || sel.id}: ${ticket.title}`);
      drawWorkers();
    } catch (e) { toast(e.message); }
  } }, proj, title, text, h("div", { class: "actions" }, h("button", { class: "btn primary", type: "submit", text: "Add and queue" })));
}

function histRow(t) {
  return h("a", { class: "qrow", href: ticketLink(t.project, t.ref) },
    h("span", {}, h("b", { text: t.title }), h("span", { class: "muted small", text: ` · ${t.project}` })),
    pill(t.jarvis) || h("span", { class: "muted small", text: t.status || "" }));
}

function historyTab(hist, sel) {
  const rows = hist.data?.tickets || [];
  if (!hist.data) return [h("p", { class: "muted", text: hist.err ? `Couldn't load the history. ${hist.err}` : "Loading…" })];
  return [sel.id === "code-reviewer" ? h("button", { class: "btn eprofile", type: "button", "data-reviews": "1", text: "Finished reviews", onclick: showReviews }) : null,
    h("section", { class: "card-block" }, h("div", { class: "slab", text: `Latest tickets of ${sel.name || sel.id}` }),
    ...(rows.length ? rows.map(histRow) : [h("p", { class: "muted", text: "No tickets yet." })]))];
}

function profileTab(c, tab) {
  const sect = (title, ...kids) => h("section", { class: "card-block eprof-sec" }, h("div", { class: "slab", text: title }), ...kids);
  const pre = t => h("pre", { class: "eprof-text", text: t });
  if (!c || (!c.data && !c.err)) return [h("p", { class: "muted", text: "Loading…" })];
  if (!c.data) return [h("p", { class: "muted", text: "Couldn't load the profile. " + c.err })];
  const d = c.data, projs = d.memory?.projects || [];
  if (tab === "skills") return [
    sect("Instructions", d.rules?.length ? h("ul", { class: "eprof-rules" }, ...d.rules.map(r => h("li", { text: r }))) : h("p", { class: "muted", text: "No instructions of their own." })),
    sect("Skills", h("p", { text: d.skills?.note || "No skills of their own." }))];
  return [sect("Memory · general", d.memory?.general ? pre(d.memory.general) : h("p", { class: "muted", text: "Nothing yet." })),
    ...projs.map(p => sect(`Memory · ${p.project}`, h("details", {}, h("summary", { text: "Show notes" }), pre(p.text)))),
    ...(projs.length ? [] : [h("p", { class: "muted small", text: "No project notes yet." })])];
}

// Up / down arrows move the selection down the list (desktop).
document.addEventListener("keydown", ev => {
  if ((ev.key !== "ArrowDown" && ev.key !== "ArrowUp") || !document.getElementById("workers") || /^(INPUT|TEXTAREA|SELECT)$/.test(ev.target.tagName)) return;
  const rows = [...document.querySelectorAll("#wlist .erow")];
  const at = rows.findIndex(r => r.getAttribute("aria-current") === "true");
  const next = rows[at + (ev.key === "ArrowDown" ? 1 : -1)];
  if (next) { ev.preventDefault(); location.hash = next.getAttribute("href"); }
});



// The Code Reviewer's history of finished reviews; tap one to read its full report (ticket 14a4ca39).
async function showReviews() {
  document.getElementById("eprof")?.remove();
  const body = h("div", { class: "eprof-body" }, h("p", { class: "muted", text: "Loading…" }));
  const sheet = h("div", { id: "eprof", class: "eprof", role: "dialog", "aria-modal": "true" },
    h("div", { class: "eprof-top" }, h("button", { class: "eprof-close", type: "button", "aria-label": "Close", text: "‹ Back", onclick: () => sheet.remove() }), h("b", { text: "Code Reviewer · finished reviews" })), body);
  document.body.append(sheet);
  const when = at => new Date(at * 1000).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const verdict = r => r.result === "clean" ? "✅ Clean" : r.result === "problems" ? `⚠️ ${r.findings} finding${r.findings === 1 ? "" : "s"}` : "Result not recorded";
  const kindOf = r => r.kind === "check" ? "fix check" : "review";
  const backRow = () => h("div", { class: "eprof-back" }, h("button", { class: "eprof-close", type: "button", text: "‹ All reviews", onclick: list }));
  const list = async () => {
    try {
      const d = await api("/api/reviews");
      body.replaceChildren(...(d.reviews.length ? d.reviews.map(r => h("button", { class: "btn eprofile", type: "button", "data-review": r.ref, onclick: () => open(r.ref) },
        h("b", { text: r.title }), h("div", { class: "muted small", text: `${r.project} · ${when(r.at)} · ${verdict(r)} · ${kindOf(r)}` })))
        : [h("p", { class: "muted", text: "No finished reviews yet." })]));
    } catch (e) { body.replaceChildren(h("p", { class: "muted", text: "Couldn't load the reviews. " + (e.message || "") })); }
  };
  const open = async ref => {
    body.replaceChildren(h("p", { class: "muted", text: "Loading…" }));
    try {
      const d = await api(`/api/reviews/${encodeURIComponent(ref)}`);
      // replaceChildren turns a null child into the text "null": only real nodes go in (ticket ae661148).
      body.replaceChildren(...[backRow(),
        h("b", { text: d.title }), h("div", { class: "muted small", text: `${d.project} · ${when(d.at)} · ${verdict(d)} · ${kindOf(d)}` }),
        d.partial ? h("p", { class: "muted small", text: "Older review: only the end of the report was kept." }) : null,
        h("pre", { class: "eprof-text", text: d.report })].filter(Boolean));
    } catch (e) { body.replaceChildren(backRow(), h("p", { class: "muted", text: "Couldn't load this review. " + (e.message || "") })); }
  };
  list();
}

function drawUsage() {
  const chips = document.getElementById("usage-chips");
  const more = document.getElementById("usage-more");
  if (!chips) return;
  const limits = workers.limits || {};
  const engine = workers.active_engine || limits.engine || "";
  const geminiLeft = (workers.accounts || [])
    .map(a => geminiFiveHour(a, engine === "antigravity" && a.active ? limits.gemini || {} : {}).left).filter(v => v != null);
  const card = usageCard(workers);
  // replaceChildren turns a null child into the text "null": only real nodes go in (ticket bc80cb03).
  chips.replaceChildren(...[
    leftChip("Claude", (limits.claude || {}).remaining),
    geminiLeft.length ? leftChip("Gemini", Math.max(...geminiLeft)) : null,
    card ? h("button", { class: "uchip more", "aria-expanded": String(usageShown), "aria-haspopup": "true", onclick: () => { usageShown = !usageShown; drawUsage(); } },
      h("span", { text: "Details" }), wIcon("chev")) : null].filter(Boolean));
  more.classList.toggle("hide", !usageShown || !card);
  more.replaceChildren(...(usageShown && card ? [card] : []));
}

// The employee behind a job: the same coloured letter and display name as in the strip (ticket da2ec42b).
function empName(id, staff) {
  if (!id) return "No employee assigned";
  const e = (staff || []).find(x => x.id === id);
  return e?.name || cap1(id);
}
function empAvatar(id, staff, cls = "") {
  if (!id) return h("span", { class: `wav none ${cls}`.trim(), "aria-hidden": "true", text: "?" });
  const av = h("span", { class: `wav ${cls}`.trim(), "data-emp-av": id, style: `background:${avatarColor(id)}`, text: empName(id, staff)[0].toUpperCase() });
  // Their own picture over the letter; if the file is missing the letter stays (ticket c9d74ae7).
  if (/^[a-z0-9-]+$/.test(id)) {
    const img = h("img", { src: `/avatars/${id}.svg`, alt: "", draggable: "false" });
    img.onerror = () => img.remove();
    av.append(img);
    av.classList.add("pic");
  }
  return av;
}

function avatarColor(name) {
  let x = 0;
  for (const c of name || "") x = (x * 31 + c.charCodeAt(0)) >>> 0;
  return ["#8b5cf6", "#f08a3c", "#5b9dff", "#30a46c", "#e5484d", "#d6409f", "#3e9bb5"][x % 7];
}

// Every account with what it has left, and buttons to switch account or engine (tickets 984496e8, ff9f2959).
let switchMsg = "";
let switching = false;

async function switchTo(body) {
  if (switching) return;
  switching = true;
  switchMsg = "Switching…";
  drawWorkers();
  try {
    const res = await api("/api/accounts/switch", { method: "POST", json: body });
    switchMsg = String(res.reply || "Done.").replace(/[`*]/g, "");
  } catch (e) {
    switchMsg = e.message || "Couldn't switch.";
  }
  switching = false;
  await pollWorkers();
  drawWorkers();
}

// A Gemini account's 5-hour reading: the same number for the chip and the panel. After its reset time passed the window is full again.
function geminiFiveHour(a, live = {}) {
  const st = accountState(a);
  const left = st.q5 ?? (st.q5Reset ? 1 : live.remaining);
  return { left: left == null ? null : left, st };
}

const pctLeft = remaining => remaining == null ? null : Math.min(100, Math.max(0, Math.round(remaining * 100)));
const levelOf = left => left == null ? "" : left <= 0 ? "danger" : left <= 20 ? "warning" : "ok";

// One limit: how much is LEFT (text and bar say the same thing) and when it comes back.
// No reading: a quiet dash, no empty bar.
function quota(label, remaining, reset = "") {
  const left = pctLeft(remaining);
  const level = levelOf(left);
  if (left == null) return h("div", { class: "quota none" }, h("span", { class: "quota-label", text: label }), h("span", { class: "muted small", text: "not reported" }));
  return h("div", { class: "quota" },
    h("div", { class: "quota-text small" },
      h("span", { class: "quota-label", text: label }),
      h("span", { class: `quota-left ${level}`.trim(), text: `${left}%` }),
      reset ? h("span", { class: "muted quota-reset", text: `resets ${reset}` }) : null),
    h("div", { class: "limit-bar-bg" }, h("div", { class: `limit-bar-fill ${level}`, style: `width: ${left}%` })));
}

function accountState(a, nowSec = Date.now() / 1000) {
  const r5 = Number(a.quota_5h_resets_at || 0);
  const rw = Number(a.quota_weekly_resets_at || 0);
  const q5Expired = r5 > 0 && r5 <= nowSec;
  const qwExpired = rw > 0 && rw <= nowSec;
  const q5 = q5Expired ? null : a.quota_5h_remaining;
  const qw = qwExpired ? null : a.quota_weekly_remaining;
  const q5Zero = q5 != null && Math.round(q5 * 100) <= 0;
  const qwZero = qw != null && Math.round(qw * 100) <= 0;
  const limited = Boolean(a.limited) || q5Zero || qwZero;
  const limitedUntil = a.limited_until || (qwZero && rw > nowSec ? rw : 0) || (q5Zero && r5 > nowSec ? r5 : 0);
  return {
    limited,
    limitedUntil,
    q5,
    q5Reset: Boolean(a.quota_5h_reset) || q5Expired,
    qw,
    weeklyResetStr: qw != null && rw > nowSec ? whenStr(rw) : (qw != null ? (a.quota_weekly_resets_str || "") : ""),
  };
}

// The account in use is a full card with both limits; the others are one compact line each.
function accountRow({ name, engine, inUse, blocked, use, quotas }) {
  const useBtn = inUse ? h("span", { class: "limit-active-pill acct-end", text: "In use" })
    : h("button", { class: "acct-btn acct-end", disabled: switching, text: "Use", "aria-label": `Use ${name}`, onclick: use });
  if (inUse) {
    return h("div", { class: "acct-row active" },
      h("div", { class: "acct-head" }, h("span", { class: "acct-engine", text: engine }), h("span", { class: "acct-name", text: name }), blocked ? h("span", { class: "limit-badge danger", text: blocked }) : null, useBtn),
      h("div", { class: "quotas" }, ...quotas));
  }
  return h("div", { class: "acct-row" },
    h("div", { class: "acct-head" }, h("span", { class: "acct-engine", text: engine }), h("span", { class: "acct-name", text: name }), useBtn),
    blocked ? h("span", { class: "limit-badge danger", text: blocked }) : null,
    h("div", { class: "quotas compact" }, ...quotas));
}

function usageCard(w) {
  const limits = w.limits || {};
  const engine = w.active_engine || limits.engine || "";
  const list = Array.isArray(w.accounts) ? w.accounts : [];
  const nowSec = Date.now() / 1000;
  const reset = (ts, str) => (ts > nowSec ? whenStr(ts) : str || "");
  const rows = [];

  const cl = limits.claude || {};
  const claudeAcct = limits.claude_account || w.claude_account || "";
  if (claudeAcct || w.claude_available || cl.remaining !== undefined) {
    rows.push(accountRow({
      name: claudeAcct || "shared login",
      engine: "Claude",
      inUse: engine === "claude",
      blocked: cl.limited_by ? `${cl.limited_by === "weekly" ? "Weekly" : "5-hour"} limit used up` : "",
      use: () => switchTo({ engine: "claude" }),
      quotas: [quota("5-hour", cl.remaining, reset(cl.resets_at, cl.resets_at_str)),
               quota("Week", cl.weekly_remaining, reset(cl.weekly_resets_at, cl.weekly_resets_str))],
    }));
  }
  list.forEach((a) => {
    const inUse = engine === "antigravity" && a.active;
    const live = inUse ? limits.gemini || {} : {};        // the tracker's own, newer reading of the account in use
    const { left, st } = geminiFiveHour(a, live);
    rows.push(accountRow({
      name: a.email,
      engine: "Gemini",
      inUse,
      blocked: st.limited ? `Limited${st.limitedUntil ? ` until ${whenStr(st.limitedUntil)}` : ""}` : "",
      use: () => switchTo({ account: a.email }),
      quotas: [quota("5-hour", left, reset(a.quota_5h_resets_at, live.resets_at_str)),
               quota("Week", st.qw ?? live.weekly_remaining, st.weeklyResetStr || live.weekly_resets_str || "")],
    }));
  });
  if (!rows.length && !switchMsg) return null;

  const brain = limits.brain_model_label || w.active_model_label || limits.active_model_label || limits.active_model || w.active_model
    || (engine === "claude" ? "Claude" : engine === "antigravity" ? "Gemini" : "");
  const worker = limits.worker_model_label || brain;
  const fb = w.fallback || limits.fallback_info || {};
  const fallback = Boolean(limits.fallback || fb.active);
  const mode = fallback ? `Auto fallback${fb.until ? ` until ${whenStr(fb.until)}` : ""}` : limits.manual_engine ? "Picked by you" : "";
  const now = [brain ? (worker !== brain ? `Brain: ${brain} · Employees: ${worker}` : brain) : "", mode].filter(Boolean).join(" · ");
  const paused = cl.paused;
  const current = rows.filter(r => r.classList.contains("active"));
  const others = rows.filter(r => !r.classList.contains("active"));
  const engineOn = engine === "antigravity" ? "gemini" : engine;
  return h("div", { class: `limit-card usage-card${fallback || paused ? " warning" : ""}` },
    h("div", { class: "limit-header" },
      h("span", { class: "limit-title", text: "Usage" }),
      h("div", { class: "seg", role: "group", "aria-label": "Engine" },
        ...[["Gemini", "gemini"], ["Claude", "claude"], ["Auto", "auto"]].map(([text, to]) => {
          const on = to === "auto" ? !limits.manual_engine : (limits.manual_engine && engineOn === to);
          return h("button", { class: `seg-btn${on ? " on" : ""}`, "aria-pressed": String(Boolean(on)), disabled: switching || (to === "auto" && !limits.manual_engine), text, onclick: () => switchTo({ engine: to }) });
        }))),
    now ? h("div", { class: "muted small", text: now }) : null,
    paused ? h("div", { class: "limit-paused small", text: `Employees paused at ${Math.round((paused.util || 0) * 100)}% · they continue after ${paused.until_str || "the reset"}` }) : null,
    ...current,
    others.length ? h("div", { class: "wsect usect", text: "Other accounts" }) : null,
    ...others,
    switchMsg ? h("div", { class: "muted small", text: switchMsg }) : null);
}

// "21:04" today, "Sun 02:57" on another day: a fallback can last until a weekly reset (ticket 0f7d5ebb).
function whenStr(ts) {
  const d = new Date(ts * 1000);
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  return d.toDateString() === new Date().toDateString()
    ? time : `${d.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

async function pollWorkers() {
  try {
    const [w, emp] = await Promise.all([api("/api/workers"), api("/api/employees").catch(() => null)]);
    workers = w;
    employees = emp && Array.isArray(emp.employees) ? emp : null;
    offline(false);
    renderSideKeepingScroll();
    drawWorkers();
  } catch (e) {
    if (e.unsure || (e.status === 401 && session)) offline(true);
  }
}

const renderSideKeepingScroll = renderSide;

// --- what Jarvis wrote on its own ------------------------------------------------------------

async function pollNews() {
  let after = Number(store.get("jarvis.after"));
  try {
    const res = await api(`/api/notifications?after=${after || 0}`);
    const items = res.items || [];
    const reads = res.reads || {};
    const replies = res.replies || [];
    if (unreadItems === null) {
      const serverUnseen = typeof res.unseen_updates === "number" ? res.unseen_updates : unread;
      if (!unread || serverUnseen === 0 || (after && Number(reads[UPDATES] || 0) >= after)) {
        setUnreadItems([]);
      } else if (serverUnseen < unread) {
        unread = serverUnseen;
        store.set("jarvis.unread", String(unread));
        renderSideKeepingScroll();
      }
    } else {
      pruneUnread(reads, Array.isArray(res.unseen_ts) ? res.unseen_ts : null);
    }
    if (open && replies.some(r => r.chat === open.id)) loadMessages(open);
    if (!items.length) {
      if (!after) store.set("jarvis.after", String(Date.now() / 1000));
      return;
    }
    store.set("jarvis.after", String(items[items.length - 1].ts));
    if (!after) return;               // first visit: old news stays in the Updates chat
    if (open && (open.id === UPDATES || items.some(i => i.chat === open.id))) loadMessages(open);
    if (items.some(i => i.chat_project === chatsOf)) renderChats(chatsOf);
    if (open?.id === UPDATES) return;
    const fresh = items.filter(i => {
      if (i.chat === open?.id) return false;
      if (i.ts <= Number(reads[UPDATES] || 0)) return false;
      if (i.chat && i.ts <= Number(reads[i.chat] || 0)) return false;
      return true;
    });
    if (!fresh.length) return;
    const existing = new Set((unreadItems || []).map(x => x.ts));
    const added = fresh.filter(i => !existing.has(i.ts)).map(i => ({ ts: i.ts, chat: i.chat || "" }));
    if (added.length) {
      setUnreadItems([...(unreadItems || []), ...added]);
    }
    fresh.slice(-3).forEach(newsToast);
  } catch { /* the next check tries again */ }
}

/** News from a chat opens that chat; the rest opens Updates. */
function newsToast(item) {
  const inChat = item.chat && item.chat_project;
  const text = (item.text || "Jarvis sent an image").replace(/\*\*|`/g, "").slice(0, 140);
  toast(inChat ? `${item.chat_title}: ${text}` : text, () => {
    location.hash = inChat ? chatLink(item.chat_project, item.chat) : chatLink(GENERAL, UPDATES);
  });
}

async function pollProjects() {
  try {
    projects = await api("/api/projects");
    renderSideKeepingScroll();
    if (chatsOf && !chats.length) renderChats(chatsOf);
  } catch { /* the next check tries again */ }
}

function tick() {
  ticks++;
  if (ticks % 10 === 0 || (!projects.length && session)) pollProjects();
  if (ticks % 10 === 0) pollNews();
  if (ticks % 5 === 0 && boardOn && document.getElementById("board")) loadBoard(boardOn.project);
  if (ticks % 2 === 0 && document.getElementById("tpane")) drawTicketPane();
  if (document.hidden) return;
  if (open && (waiting.has(open.id) || thinking.has(open.id) || !open.msgs.length || ticks % (open.id === UPDATES ? 2 : 4) === 0)) loadMessages(open);
  if ((document.getElementById("workers") || authFailCount > 0) ? ticks % 2 === 0 : ticks % 5 === 0) pollWorkers();
}

window.addEventListener("hashchange", () => { if (session) route(); });
document.addEventListener("visibilitychange", () => {
  if (session && !document.hidden) {
    pollNews();
    if (open) loadMessages(open);
  }
});
if (session) showApp();
else showLogin();
