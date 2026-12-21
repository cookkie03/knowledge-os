// Shared helpers of the dashboard page: DOM building, formatting, the API
// client, the confirmation dialog and the toast. Server data only ever enters
// the page as text (textContent), never as HTML.
"use strict";

const CSRF = document.querySelector('meta[name="kos-csrf"]').content;

// Build an element: h("td", {class: "num"}, "12", child, ...). Strings become
// text nodes; null and false children are skipped; arrays are flattened.
function h(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "class") node.className = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  const add = (child) => {
    if (child === null || child === undefined || child === false) return;
    if (Array.isArray(child)) { child.forEach(add); return; }
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  };
  children.forEach(add);
  return node;
}

// Relative time ("5 min ago", "in 2 h"); the ISO value goes in a tooltip.
function ago(iso) {
  if (!iso) return h("span", { class: "muted" }, "never");
  const minutes = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  let text;
  const size = Math.abs(minutes);
  if (size < 1) text = "now";
  else if (size < 60) text = size + " min";
  else if (size < 1440) text = Math.round(size / 60) + " h";
  else text = Math.round(size / 1440) + " d";
  if (text !== "now") text = minutes > 0 ? text + " ago" : "in " + text;
  return h("span", { title: iso }, text);
}

const number = (n) => (n === null || n === undefined ? "-" : Number(n).toLocaleString("en-US"));

function bytes(n) {
  if (!n) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
  return n.toFixed(i ? 1 : 0) + " " + units[i];
}

// Colour class of a status word.
function tone(status) {
  return { ok: "ok", success: "ok", active: "ok", failed: "bad", bad: "bad", failure: "bad",
           running: "run", activating: "run", captured: "ok", candidate: "warn", warn: "warn" }[status] || "";
}
const pill = (text, status) => h("span", { class: "pill " + tone(status || text) }, text);
const dot = (status) => h("span", { class: "dot " + tone(status) });

// GET a JSON endpoint; throws Error(message) on failure.
async function getJSON(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" } });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(body.error || response.status + " " + response.statusText);
  return body;
}

// POST an action with the CSRF token; throws Error(message) on refusal. A
// form refusal also carries error.fields (one message per field).
async function postJSON(path, payload) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-KOS-CSRF": CSRF },
    body: JSON.stringify(payload || {}),
  });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(body.error || response.status + " " + response.statusText);
    error.fields = body.fields || {};
    throw error;
  }
  return body;
}

function toast(message) {
  const box = document.getElementById("toast");
  box.textContent = message;
  box.classList.add("show");
  clearTimeout(box.hideTimer);
  box.hideTimer = setTimeout(() => box.classList.remove("show"), 3500);
}

// Ask for confirmation (ADR 6). `body` is an element or a list of elements;
// `onConfirm` runs only when the user presses Confirm.
function confirmAction(title, body, onConfirm) {
  const dialog = document.getElementById("confirm");
  document.getElementById("confirm-title").textContent = title;
  document.getElementById("confirm-body").replaceChildren(...[].concat(body));
  document.getElementById("confirm-ok").textContent = "Confirm";
  dialog.onclose = () => { if (dialog.returnValue === "ok") onConfirm(); };
  dialog.returnValue = "";
  dialog.showModal();
}

// Run an action and report the outcome; `after` refreshes what changed.
async function runAction(label, path, payload, after) {
  try {
    await postJSON(path, payload);
    toast(label + ": done");
  } catch (error) {
    toast(label + ": " + error.message);
  }
  if (after) after();
}
