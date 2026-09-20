"use strict";

// The token arrives once in the URL; the server then keeps it in a strict same-site, http-only
// cookie that this page's requests carry (the page can't read it). The header is sent only
// while the token is still in the address bar.
const token = new URLSearchParams(location.search).get("t") || "";

async function api(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: { "x-hearth-token": token, "content-type": "application/json", ...(options.headers || {}) },
  });
  if (res.status === 401) throw new Error("This page needs the link Hearth printed in the terminal.");
  const body = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) throw new Error((body && (body.error || body.detail)) || `request failed (${res.status})`);
  return body;
}

const $ = (sel) => document.querySelector(sel);
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(document.createElement(tag), props);
  for (const kid of kids.flat()) if (kid != null) node.append(kid);
  return node;
};
const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : "");

// --- tabs ------------------------------------------------------------------------------------

let activeTab = "cards";
document.querySelectorAll("#tabs button").forEach((button) => {
  button.onclick = () => {
    activeTab = button.dataset.tab;
    document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("active", b === button));
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.id === "tab-" + activeTab));
    refreshTab();
  };
});

// --- cards -----------------------------------------------------------------------------------

const LONG_FIELDS = new Set(["body", "notes", "text"]);

async function loadCards() {
  const box = $("#cards");
  box.replaceChildren(el("p", { className: "empty", textContent: "Loading…" }));
  let cards;
  try {
    cards = await api("/api/cards");
  } catch (e) {
    box.replaceChildren(el("p", { className: "msg bad", textContent: e.message }));
    return;
  }
  if (!cards.length) {
    box.replaceChildren(el("p", { className: "empty",
      textContent: "No cards waiting. Press “Run now”, or run `hearth cards make`." }));
    return;
  }
  box.replaceChildren(...cards.map(cardView));
}

function flash(text) {
  const note = el("p", { className: "msg ok", textContent: text });
  $("#cards").prepend(note);
  setTimeout(() => note.remove(), 6000);
}

function cardView(card) {
  const message = el("span", { className: "msg" });
  const inputs = new Map();
  const list = el("dl");
  for (const [key, value] of Object.entries(card.params)) {
    const text = Array.isArray(value) ? value.join(", ") : String(value);
    const input = LONG_FIELDS.has(key)
      ? el("textarea", { value: text, rows: Math.min(8, text.split("\n").length + 1) })
      : el("input", { value: text, type: "text" });
    inputs.set(key, input);
    list.append(el("dt", { textContent: key }), el("dd", {}, input));
  }

  const fire = el("button", { className: "primary", textContent: "Run this" });
  const dry = el("button", { className: "ghost", textContent: "Dry run" });
  const drop = el("button", { className: "danger", textContent: "Dismiss" });

  // Saves the fields changed on this page, but only onto the card this page is showing (the
  // server refuses if it changed meanwhile). Returns true when something was saved: the card
  // is then shown again as saved, and running it takes a fresh click, so what runs is always
  // what is on screen.
  const save = async () => {
    const changed = {};
    for (const [key, input] of inputs) {
      const original = Array.isArray(card.params[key]) ? card.params[key].join(", ") : String(card.params[key]);
      if (input.value !== original) changed[key] = input.value;
    }
    if (!Object.keys(changed).length) return false;
    await api(`/api/cards/${card.id}?expect=${encodeURIComponent(card.confirm)}`,
      { method: "PATCH", body: JSON.stringify(changed) });
    return true;
  };

  const savedFirst = async () => {
    if (!(await save())) return false;
    await loadCards();
    flash("Saved. Check the card, then press Run this again.");
    return true;
  };

  const act = async (fn, working) => {
    [fire, dry, drop].forEach((b) => (b.disabled = true));
    message.className = "msg";
    message.textContent = working;
    try {
      await fn();
    } catch (e) {
      message.className = "msg bad";
      message.textContent = e.message;
      [fire, dry, drop].forEach((b) => (b.disabled = false));
      if (/changed since you looked/.test(e.message)) setTimeout(loadCards, 1500);
    }
  };

  fire.onclick = () =>
    act(async () => {
      if (await savedFirst()) return;
      const res = await api(`/api/cards/${card.id}/fire?expect=${encodeURIComponent(card.confirm)}`, { method: "POST" });
      message.className = "msg ok";
      message.textContent = res.result;
      setTimeout(loadCards, 1200);
    }, "Running…");

  dry.onclick = () =>
    act(async () => {
      if (await savedFirst()) return;
      const res = await api(`/api/cards/${card.id}/fire?dry_run=true`, { method: "POST" });
      message.className = "msg ok";
      message.textContent = res.result;
      [fire, dry, drop].forEach((b) => (b.disabled = false));
    }, "Checking…");

  drop.onclick = () =>
    act(async () => {
      await api(`/api/cards/${card.id}/dismiss`, { method: "POST" });
      loadCards();
    }, "Dismissing…");

  return el("div", { className: "card" },
    el("h3", { textContent: card.title }),
    el("p", { className: "why", textContent: card.why }),
    list,
    el("p", { className: "why", textContent: card.consequence }),
    el("div", { className: "actions" }, fire, dry, drop,
      el("span", { className: "kind", textContent: card.action_type }), message));
}

// --- notes -----------------------------------------------------------------------------------

async function loadNotes() {
  const list = $("#note-list");
  const notes = await api("/api/notes");
  if (!notes.length) {
    list.replaceChildren(el("li", { className: "empty", textContent: "No notes yet." }));
    $("#note-body").textContent = "Run Hearth to build your knowledge base.";
    return;
  }
  list.replaceChildren(...notes.map((note) => {
    const item = el("li", { textContent: note.path, title: `${note.title} · ${note.chars} chars` });
    item.onclick = async () => {
      list.querySelectorAll("li").forEach((li) => li.classList.toggle("active", li === item));
      $("#note-body").textContent = "Loading…";
      const body = await api("/api/note?path=" + encodeURIComponent(note.path));
      $("#note-body").textContent = body.text;
    };
    return item;
  }));
}

// --- items -----------------------------------------------------------------------------------

async function loadItems() {
  const items = await api("/api/items");
  const box = $("#items");
  if (!items.length) {
    box.replaceChildren(el("p", { className: "empty", textContent: "Nothing kept yet." }));
    return;
  }
  box.replaceChildren(...items.map((item) =>
    el("div", { className: "row item" },
      el("h4", { textContent: item.title || "(untitled)" }),
      el("div", { className: "meta", textContent: `${new Date((item.ts || item.processed_at) * 1000).toLocaleDateString()} · ${item.source}` }),
      el("div", { textContent: item.summary || "" }),
      el("div", {}, item.topics.map((t) => el("span", { className: "tag", textContent: t })),
        item.people.map((p) => el("span", { className: "tag", textContent: "@" + p }))))));
}

// --- logs ------------------------------------------------------------------------------------

let logKind = "audit";
document.querySelectorAll(".logtabs button").forEach((button) => {
  button.onclick = () => {
    logKind = button.dataset.log;
    document.querySelectorAll(".logtabs button").forEach((b) => b.classList.toggle("active", b === button));
    loadLog();
  };
});

const LOG_COLUMNS = {
  audit: [["ts", "When"], ["action_type", "Action"], ["outcome", "Outcome"]],
  egress: [["ts", "When"], ["provider", "Provider"], ["task", "Task"], ["bytes", "Bytes"], ["redacted_preview", "Redacted preview"]],
  mcp_access: [["ts", "When"], ["client", "App"], ["tool", "Tool"], ["paths", "Notes"]],
  runs: [["started_at", "Started"], ["status", "Status"], ["problems", "Problems"], ["counters", "Counters"]],
};

async function loadLog() {
  const rows = await api(`/api/logs/${logKind}`);
  const box = $("#log");
  if (!rows.length) {
    box.replaceChildren(el("p", { className: "empty", textContent: "Nothing here yet." }));
    return;
  }
  const columns = LOG_COLUMNS[logKind];
  const head = el("tr", {}, columns.map(([, label]) => el("th", { textContent: label })));
  const body = rows.map((row) =>
    el("tr", {}, columns.map(([key]) =>
      el("td", { className: "wrap", textContent: key.endsWith("_at") || key === "ts" ? when(row[key]) : String(row[key] ?? "") }))));
  box.replaceChildren(el("div", { className: "table-wrap" }, el("table", {}, el("thead", {}, head), el("tbody", {}, body))));
}

// --- status + run ------------------------------------------------------------------------------

function statusView(state) {
  const cloud = state.cloud.enabled
    ? `on for ${state.cloud.tasks.join(", ")} (${state.cloud.provider}) · ${state.cloud.requests} request(s) so far`
    : "off — nothing has left this Mac";
  const rows = [
    ["Local model", state.model],
    ["Cloud", cloud],
    ["Knowledge base", `${state.notes} note(s) · ${state.kb_path}`],
    ["Items", `${state.items.keep} kept · ${state.items.junk} junk · ${state.items.sensitive} sensitive (no text stored)`],
  ];
  const table = el("table", {}, el("tbody", {}, rows.map(([k, v]) =>
    el("tr", {}, el("th", { textContent: k }), el("td", { className: "wrap", textContent: v })))));
  const sources = Object.entries(state.sources).map(([name, info]) =>
    el("tr", {},
      el("th", {}, el("span", { className: "dot " + (info.enabled ? (info.status === "available" ? "on" : "warn") : "off") }), name),
      el("td", { textContent: info.enabled ? info.status : "off" })));
  return el("div", { className: "row" }, table, el("h4", { textContent: "Sources" }),
    el("table", {}, el("tbody", {}, sources)));
}

// Why the last Run now click was refused (busy, a broken config...): shown until the next run
// starts, so the two-second refresh doesn't replace it with an older run's result.
let runRefused = "";

$("#run").onclick = async () => {
  $("#run").disabled = true;
  try {
    await api("/api/run", { method: "POST" });
    runRefused = "";
  } catch (e) {
    runRefused = e.message;
    $("#run-step").textContent = e.message;
    $("#run").disabled = false;
  }
};

async function refreshState() {
  let state;
  try {
    state = await api(performance.now() - lastInput < 60000 ? "/api/state?active=1" : "/api/state");
  } catch (e) {
    $("#summary").replaceChildren(el("span", { className: "msg bad", textContent: e.message }));
    return null;
  }
  $("#summary").replaceChildren(
    el("span", {}, el("b", { textContent: String(state.cards) }), " cards waiting"),
    el("span", {}, el("b", { textContent: String(state.items.keep) }), " items kept"),
    el("span", {}, el("b", { textContent: String(state.notes) }), " notes"),
    el("span", { textContent: state.cloud.enabled ? "cloud on" : "cloud off" }));
  if (state.config_error) {
    $("#summary").append(el("span", { className: "msg bad",
      textContent: "config.toml has an error: nothing can run until it's fixed" }));
  }
  if (state.run.running) runRefused = "";
  $("#run").disabled = state.run.running;
  $("#run-step").textContent = (state.config_error ? "config.toml has an error: " + state.config_error : "")
    || runRefused || state.run.error || state.run.step || state.run.summary || "";
  $("#run-log").textContent = state.run.lines.join("\n");
  if (activeTab === "status") $("#status").replaceChildren(statusView(state));
  return state;
}

function refreshTab() {
  const loaders = { cards: loadCards, notes: loadNotes, items: loadItems, logs: loadLog, status: () => {} };
  (loaders[activeTab] || (() => {}))();
}

// The status poll keeps Hearth's helper running only while you're using this page (a key or a
// click in the last minute): a tab left open doesn't keep it going forever.
let lastInput = performance.now();     // a clock that never steps back, unlike Date.now()
for (const kind of ["keydown", "pointerdown", "input"]) {
  addEventListener(kind, () => { lastInput = performance.now(); }, { capture: true, passive: true });
}

let wasRunning = false;
async function tick() {
  const state = await refreshState();
  if (state && wasRunning && !state.run.running) refreshTab();  // a run just finished
  wasRunning = state ? state.run.running : false;
}

refreshState().then(refreshTab);
setInterval(tick, 2000);
