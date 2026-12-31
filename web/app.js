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
const ticketLink = (project, ref) => `#/t/${encodeURIComponent(project)}/${encodeURIComponent(ref)}`;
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
    if (kind === "b" && one) return { view: "main", project: one, board: true };
    if (kind === "t" && one && two) return { view: "main", project: one, ticket: two };
  } catch { /* a broken link: go home */ }
  return { view: "home" };
}

const activeProject = () => parseRoute().project || GENERAL;

let lastHash = "";
let ticketBackTo = "";

function route() {
  const shell = document.getElementById("shell");
  if (!shell) return;
  const where = parseRoute();
  // a ticket opened from the Workers page goes back there, not to the board (ticket d0fc36d9)
  if (where.ticket && location.hash !== lastHash) ticketBackTo = lastHash.startsWith("#/workers") ? lastHash : "";
  lastHash = location.hash;
  shell.dataset.view = where.view;
  shell.dataset.page = where.workers ? (where.worker ? "workers-open" : "workers") : "";
  renderSide();
  renderChats(where.project || GENERAL);
  if (where.mac) showMac();
  else if (where.workers) showWorkers();
  else if (where.board) showBoard(where.project);
  else if (where.ticket) showTicket(where.project, where.ticket);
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
  document.getElementById("chats").replaceChildren(chatsTop(project), h("nav", { class: "list", "aria-label": `Chats in ${project}` }, boardRow,
    ...(rows.length ? rows : [h("div", { class: "empty", text: "No chats here yet." })])));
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

function showBoard(project) {
  open = null;
  if (boardOn?.project !== project) boardOn = { project, find: "", adding: false };
  const back = h("button", { class: "back", "aria-label": "Back to chats", text: "‹", onclick: () => { location.hash = projectLink(project); } });
  document.getElementById("main").replaceChildren(
    h("header", { class: "top" }, back,
      h("div", { class: "grow" }, h("h2", { text: `${project} board` }), h("div", { class: "sub", id: "board-sub" })),
      h("button", { class: "new", title: "New ticket", "aria-label": "New ticket", text: "+", onclick: () => { boardOn.adding = !boardOn.adding; drawBoardForm(); } })),
    h("div", { class: "board-bar" },
      h("input", { class: "field", type: "search", placeholder: "Find a ticket", "aria-label": "Find a ticket", value: boardOn.find,
        oninput: e => { boardOn.find = e.target.value; drawBoard(); } }),
      h("div", { class: "seg", id: "board-views", role: "group", "aria-label": "Board view" })),
    h("div", { id: "board-form" }),
    h("div", { class: "board", id: "board" }));
  drawBoardForm();
  drawBoard();
  loadBoard(project);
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
    return h("a", { class: "card", href: ticketLink(boardOn.project, t.ref) },
      h("div", { class: "title", text: t.title || "Untitled" }),
      h("div", { class: "meta" }, pill(t.jarvis), h("span", { class: "muted", text:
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

async function showTicket(project, ref) {
  open = null;
  const main = document.getElementById("main");
  const backToBoard = () => { location.hash = ticketBackTo || boardLink(project); };
  main.replaceChildren(
    h("header", { class: "top" },
      h("button", { class: "back", "aria-label": ticketBackTo ? "Back to the employees" : "Back to the board", text: "‹", onclick: backToBoard }),
      h("div", { class: "grow" }, h("h2", { id: "ticket-head", text: ref }), h("div", { class: "sub" }, ticketBackTo ? h("a", { href: ticketBackTo, text: "Employees" }) : h("a", { href: boardLink(project), text: `${project} board` })))),
    h("div", { class: "ticket", id: "ticket" }, h("p", { class: "empty", text: "Loading…" })));
  try {
    const data = await api(`/api/tickets/${encodeURIComponent(ref)}`);
    if (location.hash === ticketLink(project, ref)) drawTicket(data);
  } catch (e) {
    const box = document.getElementById("ticket");
    if ((e.status !== 401 || session) && box) box.replaceChildren(h("p", { class: "empty", text: e.message }));
  }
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

function drawTicket(data, editing = false) {
  const t = data.ticket;
  const box = document.getElementById("ticket");
  if (!box) return;
  const local = data.notion_url !== undefined;
  const again = () => { boards.delete(t.project); showTicket(t.project, t.ref); };
  const act = (label, action, cls = "btn", ask = "") => h("button", { class: cls, text: label, onclick: async () => {
    if (ask && !confirm(ask)) return;
    if (await ticketAction(t.ref, { action })) again();
  } });
  document.getElementById("ticket-head").textContent = t.title || t.ref;
  if (editing) {
    const title = h("input", { class: "field", value: t.title, "aria-label": "Title", maxlength: "200" });
    const text = h("textarea", { class: "field", rows: "16", "aria-label": "Text" });
    text.value = data.text;
    box.replaceChildren(h("form", { class: "ticket-form", onsubmit: async e => {
      e.preventDefault();
      if (await ticketAction(t.ref, { action: "edit", title: title.value, text: text.value })) again();
    } }, title, text, h("div", { class: "actions" },
      h("button", { class: "btn primary", type: "submit", text: "Save" }),
      h("button", { class: "btn", type: "button", text: "Cancel", onclick: () => drawTicket(data) }))));
    return;
  }
  let status = h("span", { class: "chip", text: t.status || "No status" });
  if (local) {
    const names = [...new Set([...(boards.get(t.project)?.columns || []), ...STATUSES, t.status].filter(Boolean))];
    status = h("select", { class: "chip", "aria-label": "Status", onchange: async e => {
      if (await ticketAction(t.ref, { action: "edit", status: e.target.value })) again();
    } }, ...names.map(name => h("option", { value: name, selected: name === t.status, text: name })));
  }
  const working = t.jarvis === "Working";
  const steps = data.log.filter(l => !l.line.startsWith("• "));
  const asking = t.jarvis === "Needs me" && t.chat
    ? h("a", { class: "needs-card", href: `#/c/${encodeURIComponent(t.project)}/${encodeURIComponent(t.chat)}/${encodeURIComponent(t.ref)}` },
      h("span", { class: "needs-tag", text: "Waiting for your answer" }),
      h("span", { class: "needs-q", text: t.question || t.note || "Jarvis needs a decision from you." }),
      h("span", { class: "needs-go", text: "Answer in the chat ›" }))
    : null;
  box.replaceChildren(...[
    asking,
    h("div", { class: "meta" }, status, pill(t.jarvis), h("span", { class: "muted small", text: [t.waits && `waits for ${t.waits}`, t.sprint, t.due && `due ${t.due.slice(0, 10)}`, t.ref].filter(Boolean).join(" · ") })),
    t.jarvis === "Needs me" ? null : t.note ? h("p", { class: "note", text: t.note }) : null,
    h("div", { class: "actions" },
      t.jarvis === "Queued" || working ? null : act("Queue for Jarvis", "queue", "btn primary"),
      working ? null : t.jarvis && t.jarvis !== "Done" ? act("Take off queue", "unqueue") : null,
      CLOSED.test(t.status) || working ? null : act("Mark done", "done"),
      local ? h("button", { class: "btn", text: "Edit", onclick: () => drawTicket(data, true) }) : null,
      CLOSED.test(t.status) || working ? null : act("Drop", "drop", "btn", `Drop "${t.title}"?`)),
    data.text ? h("div", { class: "ticket-text md" }, rich(data.text)) : h("p", { class: "muted", text: "This ticket has no text." }),
    data.log.length ? h("details", { class: "log", open: steps.length > 0 },
      h("summary", { text: `Jarvis's log (${data.log.length})` }),
      ...data.log.map(l => l.line.startsWith("• said: ") ? h("p", { class: "said", text: l.line.slice(8) })
        : h("div", { class: l.line.startsWith("• ") ? "muted small step-line" : "", text: l.line.startsWith("• ") ? "↳ " + cap1(l.line.slice(2).replace(/^running:\s*/i, "")) : l.line }))) : null,
    data.notion_url || !local ? h("a", { class: "small", href: data.notion_url || t.url, target: "_blank", rel: "noopener noreferrer", text: "Open the original page" }) : null,
  ].filter(Boolean));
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

// The Workers page: list on the left, the opened worker on the right; on a phone one at a time (ticket c70a5f70).
// #/workers shows the list, #/workers/<ref> opens a worker inside the page.
const cap1 = t => t.charAt(0).toUpperCase() + t.slice(1);
const workerSteps = new Map();     // ref -> the ticket's log lines, fetched when a worker is opened
let workerOpen = "";
let empOpen = "";                  // the employee whose card is open under the strip; the refresh keeps it
let drawnWorker = null;
let usageShown = false;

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
  document.getElementById("main").replaceChildren(
    h("header", { class: "top" },
      h("button", { class: "back", "aria-label": "Back", text: "‹", onclick: () => { location.hash = workerOpen ? "#/workers" : "#/"; } }),
      h("div", { class: "grow" }, h("h2", { text: "Employees" }), h("div", { class: "sub", id: "workers-sub" })),
      h("div", { class: "usage-anchor" },
        h("div", { class: "usage-chips", id: "usage-chips" }),
        h("div", { class: "usage-more hide", id: "usage-more" }))),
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

// Redraws replace whole blocks; put every scroll position back so reading isn't interrupted by the 6 s refresh.
function drawWorkers() {
  const keep = ["wlist", "wdetail", "workers"].map(id => document.getElementById(id));
  const tops = keep.map(el => el ? el.scrollTop : 0);
  const winTop = window.scrollY;
  const same = drawnWorker === workerOpen;      // opening another worker starts at its top
  drawnWorker = workerOpen;
  drawWorkersNow();
  if (!same) return;
  keep.forEach((el, i) => { if (el && el.scrollTop !== tops[i]) el.scrollTop = tops[i]; });
  if (window.scrollY !== winTop) window.scrollTo(0, winTop);
}

function drawWorkersNow() {
  const list = document.getElementById("wlist");
  if (!list || !workers) return;
  const n = workers.count;
  document.getElementById("workers-sub").textContent = n ? `${n} running` : "Nobody is working";
  drawUsage();
  const items = workers.workers || [];
  const shown = workerOpen || items[0]?.ref || "";
  const note = workers.error || (workers.waiting ? `Next in line: ${workers.waiting}` : n ? "" : "No tickets are being worked on right now.");
  const staff = employees ? employees.employees : [];
  // Compact strip: one circle per employee, tap one for its card; every running job is listed directly under it (ticket c82b612f).
  const busyOf = e => e.state === "busy" && e.ticket;
  const working = staff.filter(busyOf).length;
  if (empOpen && !staff.some(e => e.id === empOpen)) empOpen = "";
  const stripScroll = list.querySelector(".estrip")?.scrollLeft || 0;
  const chip = e => h("button", { class: `echip${busyOf(e) ? " work" : " idle"}${e.id === empOpen ? " on" : ""}`, type: "button",
      "data-emp": e.id, "aria-expanded": String(e.id === empOpen), "aria-label": `${e.name || e.id}: ${busyOf(e) ? "working" : "idle"}`,
      onclick: () => { empOpen = empOpen === e.id ? "" : e.id; drawWorkers(); } },
    h("span", { class: "wav", style: `background:${avatarColor(e.id)}`, text: (e.name || e.id || "?")[0].toUpperCase() }),
    h("i", { class: "edot" }), h("span", { class: "ename", text: e.name || e.id }));
  const cardFor = e => {
    const busy = busyOf(e);
    const inner = [
      h("span", { class: "wline" }, h("b", { text: e.name || e.id }),
        h("span", { class: `tag emp-state ${busy ? "ok" : "idle"}`, text: busy ? "Working" : "Idle" })),
      h("span", { class: "muted small", text: e.job || "" }),
      busy ? h("span", { class: "wtitle", text: `${e.project} · ${e.title || e.ticket}` }) : null,
      busy ? h("span", { class: "wnow small" }, h("i", { class: "live" }), h("span", { class: "muted", text: e.plain_step || "Getting started" })) : null,
      busy && (e.also || []).length ? h("span", { class: "muted small", text: `Also on ${e.also.length} more` }) : null].filter(Boolean);
    return busy ? h("a", { class: "ecard", href: `#/workers/${encodeURIComponent(e.ticket)}`, "data-card": e.id }, ...inner)
      : h("div", { class: "ecard", "data-card": e.id }, ...inner);
  };
  const jobRow = w => h("a", { class: `wrow${w.ref === shown ? " on" : ""}`, href: `#/workers/${encodeURIComponent(w.ref)}`, "data-ref": w.ref },
    empAvatar(w.employee, staff),
    h("span", { class: "grow" },
      h("span", { class: "wline" }, h("b", { class: w.employee ? "" : "noemp", text: empName(w.employee, staff) }), h("span", { class: "muted small", text: ago(w.started) === "now" ? "just now" : ago(w.started) })),
      h("span", { class: "wtitle", text: w.plain_title || w.title }),
      h("span", { class: "muted small", text: w.project }),
      h("span", { class: "wnow small" }, h("i", { class: "live" }), h("span", { class: "muted", text: w.plain_step || "Getting started" })),
      stageDots(w)));
  const openEmp = staff.find(e => e.id === empOpen);
  list.replaceChildren(...[
    staff.length ? h("div", { class: "ehead" },
      h("div", { class: "estrip" }, ...staff.map(chip)),
      h("span", { class: "epill", text: `${working} working · ${staff.length - working} idle` })) : null,
    openEmp ? cardFor(openEmp) : null,
    openEmp ? h("button", { class: "btn eprofile", type: "button", "data-profile": openEmp.id, text: "Instructions, skills and memory", onclick: () => showEmpProfile(openEmp.id) }) : null,
    openEmp && openEmp.id === "code-reviewer" ? h("button", { class: "btn eprofile", type: "button", "data-reviews": "1", text: "Finished reviews", onclick: showReviews }) : null,
    h("div", { class: "wsect", text: `Tasks · ${items.length} running` }),
    ...items.map(jobRow),
    note ? h("p", { class: "muted wnote", text: note }) : null].filter(Boolean));
  const strip = list.querySelector(".estrip");
  if (strip && stripScroll) strip.scrollLeft = stripScroll;
  drawWorkerDetail(items.find(w => w.ref === shown));
}

// Read-only profile of an employee in its own full-screen sheet, so long text never pushes the running tasks down (ticket 28a33d62).
async function showEmpProfile(id) {
  document.getElementById("eprof")?.remove();
  const body = h("div", { class: "eprof-body" }, h("p", { class: "muted", text: "Loading…" }));
  const close = () => sheet.remove();
  const sheet = h("div", { id: "eprof", class: "eprof", role: "dialog", "aria-modal": "true" },
    h("div", { class: "eprof-top" }, h("button", { class: "eprof-close", type: "button", "aria-label": "Close", text: "‹ Back", onclick: close }), h("b", { text: "Employee" })), body);
  document.body.append(sheet);
  const sect = (title, ...kids) => h("section", {}, h("div", { class: "wsect", text: title }), ...kids);
  const pre = t => h("pre", { class: "eprof-text", text: t });
  try {
    const d = await api(`/api/employees/${encodeURIComponent(id)}`);
    const projects = d.memory?.projects || [];
    body.replaceChildren(
      h("div", { class: "wd-emp" }, empAvatar(d.id, [d], "big"), h("div", {}, h("b", { class: "wd-ename", text: d.name }), h("div", { class: "muted small", text: d.job }))),
      sect("Instructions", d.rules?.length ? h("ul", { class: "eprof-rules" }, ...d.rules.map(r => h("li", { text: r }))) : h("p", { class: "muted", text: "No instructions of their own." })),
      sect("Skills", h("p", { text: d.skills?.note || "No skills of their own." })),
      sect("Memory · general", d.memory?.general ? pre(d.memory.general) : h("p", { class: "muted", text: "Nothing yet." })),
      ...projects.map(p => sect(`Memory · ${p.project}`, h("details", {}, h("summary", { text: "Show notes" }), pre(p.text)))),
      ...(projects.length ? [] : [h("p", { class: "muted small", text: "No project notes yet." })]));
  } catch (e) {
    body.replaceChildren(h("p", { class: "muted", text: "Couldn't load this employee. " + (e.message || "") }));
  }
}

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
  return h("span", { class: `wav ${cls}`.trim(), "data-emp-av": id, style: `background:${avatarColor(id)}`, text: empName(id, staff)[0].toUpperCase() });
}

function avatarColor(name) {
  let x = 0;
  for (const c of name || "") x = (x * 31 + c.charCodeAt(0)) >>> 0;
  return ["#8b5cf6", "#f08a3c", "#5b9dff", "#30a46c", "#e5484d", "#d6409f", "#3e9bb5"][x % 7];
}

function drawWorkerDetail(w) {
  const box = document.getElementById("wdetail");
  if (!box) return;
  document.getElementById("workers").dataset.open = workerOpen ? "1" : "";
  if (!w) {
    delete box.dataset.sig;
    box.replaceChildren(...[h("p", { class: "empty", text: workerOpen ? "This job has finished. Its result is in the ticket." : "" }),
      workerOpen ? h("a", { class: "btn", href: "#/workers", text: "Back to the employees" }) : null].filter(Boolean));
    return;
  }
  // Keep the last steps on screen while fresh ones load: dropping them shortened the page and the browser clamped the scroll to the top.
  let cached = workerSteps.get(w.ref);
  if (!cached) workerSteps.set(w.ref, cached = { data: null, at: 0, busy: false });
  if (!cached.busy && Date.now() - cached.at > 20000) {
    cached.busy = true;
    api(`/api/tickets/${encodeURIComponent(w.ref)}`).then(d => { cached.data = d; cached.at = Date.now(); cached.busy = false; drawWorkers(); }, () => { cached.at = Date.now(); cached.busy = false; });
  }
  const data = cached.data;
  // The worker's own sentences in order, each tool step as a short line beneath (ticket 309586a5).
  const feed = (data?.log || []).filter(l => l.line.startsWith("• ")).slice(-40)
    .map(l => l.line.startsWith("• said: ") ? { said: l.line.slice(8) } : { step: cap1(l.line.slice(2).replace(/^running:\s*/i, "")) });
  const stage = stageText(w);
  // Nothing new to show: leave the page alone. Rebuilding identical content still resets scroll, selection and the open "Technical details".
  const sig = JSON.stringify([w, employees?.employees?.map(e => e.name), feed, data?.ticket?.note || "", runningFor(w)]);
  if (box.dataset.sig === sig && box.firstChild) return;
  box.dataset.sig = sig;
  const techOpen = box.querySelector("details.tech")?.open;
  const tech = [w.ref, w.model_label || w.model, w.account, w.host].filter(Boolean).join(" · ");
  const staff = employees ? employees.employees : [];
  box.replaceChildren(h("div", { class: "wd" },
    h("div", { class: "wd-emp" }, empAvatar(w.employee, staff, "big"),
      h("div", {}, h("div", { class: "wd-label", text: "Working on it" }), h("b", { class: `wd-ename${w.employee ? "" : " noemp"}`, text: empName(w.employee, staff) }))),
    h("div", { class: "wd-head" },
      h("span", { class: "tag", text: w.project }),
      stage ? h("span", { class: "tag ok", text: stage }) : null,
      h("span", { class: "muted small wd-time" }, wIcon("clock"), h("span", { text: runningFor(w) }))),
    h("h3", { class: "wd-title", text: w.plain_title || w.title }),
    h("div", { class: "wd-now" },
      h("div", { class: "wd-label", text: "Right now" }),
      h("div", { class: "wd-step", text: w.plain_step || "Getting started" }),
      w.stalled ? h("div", { class: "small warn", text: "It seems stuck and is being restarted." }) : null,
      stageDots(w)),
    feed.length ? h("div", {},
      h("div", { class: "wsect", text: "What it did" }),
      h("div", { class: "wfeed" }, ...feed.map(e => e.said ? h("p", { class: "said", text: e.said })
        : h("div", { class: "step-line muted small", text: "↳ " + e.step })))) : null,
    data?.ticket?.note ? h("div", {}, h("div", { class: "wsect", text: "Result so far" }), h("p", { text: data.ticket.note })) : null,
    h("a", { class: "btn open-ticket", href: ticketLink(w.project, w.ref) }, h("span", { text: "Open the ticket" }), wIcon("ext")),
    h("details", { class: "tech", open: techOpen }, h("summary", { text: "Technical details" }),
      h("div", { class: "small muted", text: tech }), h("div", { class: "small muted", text: w.title }))));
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
