// Page controller: hash routing, data loading per section and live updates
// over Server-Sent Events (the server says which parts changed; only the
// visible section is refetched).
"use strict";

const SECTIONS = ["overview", "search", "sources", "documents", "facts", "duplicates", "logs", "jobs", "history", "review"];
const LOG_NAMES = ["journal-capture", "journal-sync", "journal-backup", "hooks", "capture", "dashboard-jobs", "journal-mcp", "journal-dashboard"];
const view = {
  section: "overview", factStatus: "candidate", factText: "", logName: "journal-capture", near: false,
  search: { q: "", mode: "semantic", source: "", kind: "", result: null, error: "", loading: false, diagnostics: false },
  docs: { source: "", kind: "", title: "", since: "", sort: "updated", offset: 0 },
  embedding: null,
};

// The section named by the hash; "#/documents/<id>" is the document page.
function currentSection() {
  const name = (location.hash || "").replace(/^#\/?/, "");
  const match = /^documents\/(\d+)$/.exec(name);
  if (match) { view.documentId = match[1]; return "document"; }
  return SECTIONS.includes(name) ? name : "overview";
}

function show(...nodes) {
  document.getElementById("main").replaceChildren(...nodes.flat());
}

// Load and draw the visible section. Errors are shown in place.
async function refresh() {
  const section = currentSection();
  view.section = section;
  const navSection = section === "document" ? "documents" : section;
  document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("on", a.dataset.section === navSection));
  try {
    if (section === "overview") {
      const [overview, candidates] = await Promise.all([getJSON("/api/overview"), getJSON("/api/facts?status=candidate&limit=50")]);
      show(overviewSection(overview, candidates.facts));
    } else if (section === "search") {
      show(await searchSection(view));
    } else if (section === "documents") {
      show(await documentsSection(view));
    } else if (section === "document") {
      show(await documentPage(view.documentId));
    } else if (section === "sources") {
      show(await sourcesPage());
    } else if (section === "facts") {
      let query = view.factStatus === "all" ? "" : "status=" + view.factStatus + "&";
      if (view.factText) query += "text=" + encodeURIComponent(view.factText) + "&";
      const data = await getJSON("/api/facts?" + query + "limit=200");
      const textFilter = h("form", { onsubmit: (event) => { event.preventDefault(); view.factText = event.target.elements.text.value; refresh(); } },
        h("input", { name: "text", type: "search", value: view.factText, placeholder: "text contains", maxlength: "200" }));
      const filters = h("div", { class: "toolbar" }, ["candidate", "active", "superseded", "retired", "all"].map((status) =>
        h("button", { class: view.factStatus === status ? "on" : "", onclick: () => { view.factStatus = status; refresh(); } },
          status + (status === "all" ? "" : " (" + (data.counts[status] || 0) + ")"))), textFilter);
      show(h("div", { class: "card" }, h("h2", {}, "Facts", filters), factsTable(data.facts)));
    } else if (section === "duplicates") {
      show(h("p", { class: "muted" }, "Loading the duplicate report..."));
      const report = await getJSON("/api/duplicates?near=" + (view.near ? "1" : "0"));
      show(duplicatesSection(report, view.near, () => { view.near = true; refresh(); }));
    } else if (section === "logs") {
      const data = await getJSON("/api/logs/" + view.logName + "?lines=300");
      const picker = h("select", { onchange: (event) => { view.logName = event.target.value; refresh(); } },
        LOG_NAMES.map((name) => h("option", { value: name, selected: name === view.logName }, name)));
      const pre = h("pre", { class: "log mono" }, data.lines.join("\n") || "(empty)");
      show(h("div", { class: "card" }, h("h2", {}, "Logs", picker), pre));
      pre.scrollTop = pre.scrollHeight;
    } else if (section === "jobs") {
      show(await jobsSection(view));
    } else if (section === "review") {
      show(await reviewSection(view));
    } else if (section === "history") {
      show(await historySection(view));
    }
  } catch (error) {
    show(h("div", { class: "card" }, h("h2", {}, "Cannot load this section"), h("p", { class: "err" }, error.message)));
  }
}

// Which sections each changed part (from the server watcher) affects.
const AFFECTS = {
  store: ["overview", "sources", "documents", "duplicates"],
  sources: ["overview", "sources"],
  facts: ["overview", "facts", "review"],
  proposals: ["overview", "facts", "review"],
  logs: ["logs", "jobs"],
  jobs: ["overview", "jobs", "sources"],
  units: ["overview", "sources", "jobs", "logs"],
  embedding: ["overview", "search"],
};
// The history has no live signal: it is read when its section is opened.

let pending = null;
function onChange(parts) {
  if (parts.includes("embedding")) loadEmbedding();
  if (parts.includes("proposals")) loadReviewBadge();
  const hit = parts.some((part) => (AFFECTS[part] || []).includes(view.section));
  // An open source form is never redrawn under the owner's hands.
  if (!hit || (view.section === "sources" && sourceForm)) return;
  clearTimeout(pending);
  // While a confirmation dialog is open, wait instead of redrawing under it.
  pending = setTimeout(function again() {
    // Also wait while the owner types in a filter or search box of the page.
    const typing = document.activeElement && document.activeElement.matches("#main input, #main textarea");
    if (document.getElementById("confirm").open || typing) { pending = setTimeout(again, 1000); return; }
    if (view.section === "duplicates") view.near = false;
    refresh();
  }, 300);
}

function setLive(state, text) {
  document.getElementById("live").className = "live " + state;
  document.getElementById("live-text").textContent = text;
}

// The browser reconnects an EventSource by itself after an error.
function connect() {
  const source = new EventSource("/api/events");
  source.onopen = () => setLive("ok", "live");
  source.onerror = () => setLive("warn", "reconnecting");
  source.addEventListener("change", (event) => {
    try { onChange(JSON.parse(event.data).parts || []); } catch (error) { /* ignore a malformed event */ }
    setLive("ok", "live · updated " + new Date().toLocaleTimeString());
  });
}

// The embedding indicator of the side bar. It is always visible, because a
// failing embedder silently turns every search into a keyword search. The
// state comes from the real outcome of recent query embeddings (hooks, MCP
// and dashboard searches), not only from whether Ollama answers.
function drawEmbedding(state) {
  const box = document.getElementById("embed");
  const level = state ? state.level : "unknown";
  box.className = "embed " + (level === "ok" ? "" : level);
  const nodes = [dot(level === "ok" ? "ok" : level === "unknown" ? "" : level), h("span", {}, state ? state.message : "Embeddings: state unknown")];
  if (state) {
    const q = state.queries;
    // ago() returns an element, so the parts stay separate children.
    if (q.last_ok_at) nodes.push(h("span", { class: "detail" }, "last ok ", ago(q.last_ok_at), q.last_ok_seconds != null ? " (" + q.last_ok_seconds + " s)" : ""));
    if (q.state === "failing") nodes.push(h("span", { class: "detail" }, q.failures_in_row + " failed in a row, last ", ago(q.last_error_at)));
    if (q.state === "failing" && q.last_error) nodes.push(h("span", { class: "detail" }, q.last_error));
  }
  nodes.push(h("button", { type: "button", onclick: testEmbedding }, "Test now"));
  box.replaceChildren(...nodes);
}

async function loadEmbedding() {
  try { view.embedding = await getJSON("/api/embedding"); } catch (error) { view.embedding = null; }
  drawEmbedding(view.embedding);
}

async function testEmbedding(event) {
  const button = event.target;
  button.disabled = true;
  button.textContent = "Testing...";
  try { view.embedding = await postJSON("/api/embedding/test", {}); drawEmbedding(view.embedding); } catch (error) { toast(error.message); loadEmbedding(); }
}

window.addEventListener("hashchange", () => { view.near = false; sourceForm = null; refresh(); });
refresh();
connect();
loadEmbedding();
loadReviewBadge();
setInterval(loadEmbedding, 60000);
