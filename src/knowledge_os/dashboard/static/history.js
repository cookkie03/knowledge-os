// Query history section (ADR 14, docs/specs/dashboard-v4.md section 8). The
// history is optional and off by default; this page shows its state, the
// searches it kept with what may have gone wrong, and deletes it after a
// typed confirmation. All server text enters through h().
"use strict";

const PROBLEMS = ["no results", "keyword fallback", "low score", "slow"];

// Ask for "delete" before removing the whole history.
function deleteHistoryDialog(data) {
  const typed = h("input", { placeholder: "type delete", autocomplete: "off", class: "full" });
  confirmAction("Delete the query history", [
    h("p", {}, number(data.summary.total) + " searches (" + bytes(data.bytes) + ") will be deleted. This cannot be undone."),
    h("label", {}, "Type delete to confirm", typed)],
  () => {
    if (typed.value.trim() !== "delete") { toast("Delete history: not confirmed"); return; }
    runAction("Delete history", "/api/history/delete", { confirm: "delete" }, refresh);
  });
}

// One kept search: when, who, the query, its outcome and its problems.
function historyRow(entry) {
  const slowest = entry.slowest ? entry.slowest.name + " " + Math.round(entry.slowest.ms) + " ms" : "-";
  return h("tr", {},
    h("td", {}, ago(entry.at)), h("td", {}, entry.caller), h("td", {}, entry.query),
    h("td", {}, entry.mode + (entry.fallback ? " (fallback)" : "")),
    h("td", { class: "num" }, number(entry.hits)),
    h("td", { class: "num" }, entry.top_dense === null || entry.top_dense === undefined ? "-" : String(entry.top_dense)),
    h("td", { class: "num" }, Math.round(entry.total_ms) + " ms"), h("td", { class: "muted" }, slowest),
    h("td", {}, entry.problems.map((p) => [pill(p, "warn"), " "])));
}

async function historySection(view) {
  const data = await getJSON("/api/history" + (view.historyProblems ? "?problems=1" : ""));
  const state = data.enabled
    ? [pill("on", "ok"), " kept for " + data.days + " days, at most " + data.max_mb + " MB · now " + bytes(data.bytes)]
    : [pill("off", ""), " Nothing is recorded. To switch it on, add ", h("code", {}, "[history] enabled = true"),
      " to config.toml and restart the dashboard and the MCP server (ADR 14)."];
  const nodes = [h("div", { class: "card" }, h("h2", {}, "Query history"), h("p", {}, ...state),
    h("p", { class: "muted" }, "Recorded: dashboard searches, kos search and the MCP search tool. Not recorded: the prompt hook. ",
      "Queries are scrubbed of secrets and kept only in this file, readable by you alone; they are not in backups."),
    data.summary.total ? h("button", { class: "danger", onclick: () => deleteHistoryDialog(data) }, "Delete history") : null)];
  if (!data.summary.total) {
    nodes.push(h("div", { class: "card" }, h("p", { class: "muted" }, "No searches kept.")));
    return nodes;
  }
  const s = data.summary;
  const counts = PROBLEMS.map((p) => h("span", {}, pill(p, s[p] ? "warn" : ""), " " + number(s[p]) + "  "));
  const filters = h("div", { class: "toolbar" },
    h("button", { class: view.historyProblems ? "" : "on", onclick: () => { view.historyProblems = false; refresh(); } }, "all (" + number(s.total) + ")"),
    h("button", { class: view.historyProblems ? "on" : "", onclick: () => { view.historyProblems = true; refresh(); } }, "problems only (" + number(s.problems) + ")"));
  nodes.push(h("div", { class: "card" }, h("h2", {}, "Searches", filters),
    h("p", {}, ...counts, h("span", { class: "muted" }, " · low score: best dense score below " + data.low_score + "; slow: over " + data.slow_ms + " ms")),
    data.entries.length
      ? table(["When", "Caller", "Query", "Mode", "#Hits", "#Best dense", "#Time", "Slowest stage", "Problems"], data.entries.map(historyRow))
      : h("p", { class: "muted" }, "No searches with problems.")));
  return nodes;
}
