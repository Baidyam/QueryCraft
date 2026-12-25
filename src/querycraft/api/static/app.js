// QueryCraft web UI. Plain JS, no build step, no dependencies.
//
// Security: everything the model or the database produced is untrusted text.
// It is only ever written with textContent / createElement, never parsed as HTML,
// and the server sends a Content-Security-Policy that blocks inline scripts.
"use strict";

const KEY_STORAGE = "querycraft.key"; // sessionStorage: gone when the tab closes
const MAX_CHARS = 500;
const EXAMPLES = [
  "Which 5 states have the most customers?",
  "What is the average order value?",
  "How many orders were placed each month in 2017?",
  "What percentage of delivered orders arrived late?",
  "Top 10 product categories by revenue, in English",
  "Who are our most valuable customers?",
];

const $ = (id) => document.getElementById(id);
const history = []; // {question, data} for this page session
let current = null; // the response on screen

// ------------------------------------------------------------------ key
function getKey() {
  return sessionStorage.getItem(KEY_STORAGE) || "";
}

function showKeyPanel(open) {
  $("key-panel").hidden = !open;
  $("key-toggle").setAttribute("aria-expanded", String(open));
  if (open) $("key-input").focus();
}

function updateKeyButton() {
  $("key-toggle").textContent = getKey() ? "API key ✓" : "Set API key";
}

// ---------------------------------------------------------------- status
function setStatus(text, kind) {
  const el = $("status");
  el.hidden = !text;
  el.textContent = text || "";
  el.className = "status" + (kind ? " " + kind : "");
}

// ---------------------------------------------------------------- render
const NUMBER_FMT = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });

function formatCell(v) {
  if (v === null || v === undefined) return "–";
  if (typeof v === "number") return NUMBER_FMT.format(v);
  return String(v);
}

function renderTable(columns, rows) {
  const wrap = $("table-wrap");
  wrap.replaceChildren();
  if (!columns.length || !rows.length) return;
  const numeric = columns.map((_, i) => rows.every((r) => r[i] === null || typeof r[i] === "number"));
  const table = document.createElement("table");
  const thead = table.createTHead().insertRow();
  columns.forEach((c, i) => {
    const th = document.createElement("th");
    th.scope = "col";
    th.textContent = c;
    if (numeric[i]) th.className = "num";
    thead.appendChild(th);
  });
  const tbody = table.createTBody();
  rows.forEach((r) => {
    const tr = tbody.insertRow();
    r.forEach((v, i) => {
      const td = tr.insertCell();
      td.textContent = formatCell(v);
      if (numeric[i]) td.className = "num";
    });
  });
  wrap.appendChild(table);
}

const STATUS_LABEL = {
  answered: "Answered",
  clarify: "Needs clarification",
  refused: "Refused",
  failed: "Could not answer",
};

function renderResult(data) {
  current = data;
  $("result").hidden = false;
  const badge = $("badge");
  badge.textContent = STATUS_LABEL[data.status] || data.status;
  badge.className = "badge " + data.status;

  const meta = [];
  if (data.cached) meta.push("cached");
  if (data.latency_ms) meta.push((data.latency_ms / 1000).toFixed(1) + " s");
  meta.push("$" + (data.cost_usd || 0).toFixed(4));
  if (data.query_id) meta.push("id " + data.query_id.slice(0, 8));
  $("meta").textContent = meta.join(" · ");

  let text = data.answer;
  if (data.status === "clarify") text = data.clarifying_question;
  if (data.status === "refused" || data.status === "failed") text = data.error;
  $("answer").textContent = text || "";

  const ul = $("assumptions");
  ul.replaceChildren();
  (data.assumptions || []).forEach((a) => {
    const li = document.createElement("li");
    li.textContent = "Assumed: " + a;
    ul.appendChild(li);
  });

  renderTable(data.columns || [], data.rows || []);
  $("truncated").hidden = !data.truncated;
  $("sql-box").hidden = !data.sql;
  $("sql").textContent = data.sql || "";
  $("sql-box").open = false;

  document.querySelectorAll(".feedback button").forEach((b) => {
    b.classList.remove("chosen");
    b.disabled = !data.query_id;
  });
  $("feedback-msg").textContent = "";
}

function renderHistory() {
  const ol = $("history");
  ol.replaceChildren();
  $("history-empty").hidden = history.length > 0;
  history.slice().reverse().forEach((h) => {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = h.question;
    btn.addEventListener("click", () => {
      $("question").value = h.question;
      updateCount();
      setStatus("");
      renderResult(h.data);
    });
    const s = document.createElement("span");
    s.className = "hstatus";
    s.textContent = STATUS_LABEL[h.data.status] || h.data.status;
    li.append(btn, s);
    ol.appendChild(li);
  });
}

// -------------------------------------------------------------- requests
async function api(path, body) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: "Bearer " + getKey() },
    body: JSON.stringify(body),
  });
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  return { res, data };
}

function errorText(res, data) {
  const detail = data && typeof data.detail === "string" ? data.detail : "";
  if (res.status === 401) return "Your API key is missing or not valid. Set it with the API key button.";
  if (res.status === 429) {
    const wait = res.headers.get("Retry-After");
    return detail + (wait ? ` Try again in ${wait} s.` : "");
  }
  if (res.status === 422) return detail || "Please check the question (1 to 500 characters).";
  return detail || `The service returned an error (HTTP ${res.status}).`;
}

async function ask(question) {
  if (!getKey()) {
    showKeyPanel(true);
    setStatus("Set your API key first.", "error");
    return;
  }
  const btn = $("ask-btn");
  btn.disabled = true;
  setStatus("Thinking: writing SQL, checking it, running it…", "loading");
  try {
    const { res, data } = await api("/v1/ask", { question });
    if (!res.ok || !data) {
      setStatus(errorText(res, data), "error");
      if (res.status === 401) showKeyPanel(true);
      return;
    }
    setStatus("");
    renderResult(data);
    history.push({ question, data });
    renderHistory();
  } catch (e) {
    setStatus("Could not reach the service. Is it running?", "error");
  } finally {
    btn.disabled = false;
  }
}

async function sendFeedback(rating, button) {
  if (!current || !current.query_id) return;
  const { res, data } = await api("/v1/feedback", { query_id: current.query_id, rating });
  document.querySelectorAll(".feedback button").forEach((b) => b.classList.remove("chosen"));
  if (res.ok) {
    button.classList.add("chosen");
    $("feedback-msg").textContent =
      data && data.cache_evicted
        ? "Thanks. This answer was removed from the cache; the next ask is generated fresh."
        : "Thanks, recorded.";
  } else {
    $("feedback-msg").textContent = "Could not record feedback.";
  }
}

// ------------------------------------------------------------------ wiring
function updateCount() {
  $("count").textContent = `${$("question").value.length} / ${MAX_CHARS}`;
}

function init() {
  updateKeyButton();
  renderHistory();

  $("key-toggle").addEventListener("click", () => showKeyPanel($("key-panel").hidden));
  $("key-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const v = $("key-input").value.trim();
    if (v) sessionStorage.setItem(KEY_STORAGE, v);
    $("key-input").value = "";
    updateKeyButton();
    showKeyPanel(false);
    setStatus("");
  });
  $("key-clear").addEventListener("click", () => {
    sessionStorage.removeItem(KEY_STORAGE);
    $("key-input").value = "";
    updateKeyButton();
  });

  const q = $("question");
  q.addEventListener("input", updateCount);
  q.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      $("ask-form").requestSubmit();
    }
  });
  $("ask-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const question = q.value.trim();
    if (question) ask(question);
  });

  const ex = $("examples");
  EXAMPLES.forEach((text) => {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = text;
    b.addEventListener("click", () => {
      q.value = text;
      updateCount();
      ask(text);
    });
    ex.appendChild(b);
  });

  document.querySelectorAll(".feedback button").forEach((b) =>
    b.addEventListener("click", () => sendFeedback(Number(b.dataset.rating), b))
  );
  $("copy-sql").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("sql").textContent);
      $("copy-sql").textContent = "Copied";
      setTimeout(() => ($("copy-sql").textContent = "Copy"), 1500);
    } catch {
      /* clipboard blocked: the SQL is still selectable */
    }
  });

  if (!getKey()) showKeyPanel(true);
  q.focus();
}

document.addEventListener("DOMContentLoaded", init);
