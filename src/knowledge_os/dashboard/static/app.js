// Page controller: hash routing, data loading per section and live updates
// over Server-Sent Events (the server says which parts changed; only the
// visible section is refetched).
"use strict";

const SECTIONS = ["overview", "sources", "facts", "duplicates", "logs", "jobs"];
const LOG_NAMES = ["journal-capture", "journal-sync", "hooks", "capture", "dashboard-jobs", "journal-mcp", "journal-dashboard"];
const view = { section: "overview", factStatus: "candidate", logName: "journal-capture", near: false };

function currentSection() {
  const name = (location.hash || "").replace(/^#\/?/, "");
  return SECTIONS.includes(name) ? name : "overview";
}

function show(...nodes) {
  document.getElementById("main").replaceChildren(...nodes.flat());
}

// Load and draw the visible section. Errors are shown in place.
async function refresh() {
  const section = currentSection();
  view.section = section;
  document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("on", a.dataset.section === section));
  try {
    if (section === "overview") {
      const [overview, candidates] = await Promise.all([getJSON("/api/overview"), getJSON("/api/facts?status=candidate&limit=50")]);
      show(overviewSection(overview, candidates.facts));
    } else if (section === "sources") {
      const overview = await getJSON("/api/overview");
      show(card("Sources", sourcesTable(overview.sources, true)), card("Timers", unitsTable(overview.units)));
    } else if (section === "facts") {
      const query = view.factStatus === "all" ? "" : "status=" + view.factStatus + "&";
      const data = await getJSON("/api/facts?" + query + "limit=200");
      const filters = h("div", { class: "toolbar" }, ["candidate", "active", "superseded", "retired", "all"].map((status) =>
        h("button", { class: view.factStatus === status ? "on" : "", onclick: () => { view.factStatus = status; refresh(); } },
          status + (status === "all" ? "" : " (" + (data.counts[status] || 0) + ")"))));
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
      const [overview, log] = await Promise.all([getJSON("/api/overview"), getJSON("/api/logs/dashboard-jobs?lines=100")]);
      show(jobsSection(overview, log));
    }
  } catch (error) {
    show(h("div", { class: "card" }, h("h2", {}, "Cannot load this section"), h("p", { class: "err" }, error.message)));
  }
}

// Which sections each changed part (from the server watcher) affects.
const AFFECTS = {
  store: ["overview", "sources", "duplicates"],
  sources: ["overview", "sources"],
  facts: ["overview", "facts"],
  logs: ["logs", "jobs"],
  jobs: ["overview", "jobs"],
  units: ["overview", "sources", "jobs", "logs"],
};

let pending = null;
function onChange(parts) {
  const hit = parts.some((part) => (AFFECTS[part] || []).includes(view.section));
  if (!hit) return;
  clearTimeout(pending);
  // While a confirmation dialog is open, wait instead of redrawing under it.
  pending = setTimeout(function again() {
    if (document.getElementById("confirm").open) { pending = setTimeout(again, 1000); return; }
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

window.addEventListener("hashchange", () => { view.near = false; refresh(); });
refresh();
connect();
