// Renderers of the dashboard sections. Each takes data already fetched by
// app.js and returns DOM nodes; actions call refresh() (app.js) when done.
"use strict";

const JOB_INFO = {
  ingest: ["systemctl --user start kos-sync.service", "The nightly sync, now: ingest of all sources, then dream. Takes the ingest lock; usually several minutes. Progress shows under Jobs."],
  capture: ["systemctl --user start kos-capture.service", "Targeted run over session sources. No lock, no deletions."],
  dream: ["kos dream", "Promotes candidate facts with enough evidence and reports similar facts. Result under Jobs."],
  backup: ["kos backup", "Writes a consistent copy of the database and prunes old copies. With a backup target it is also copied there."],
};

const card = (title, ...content) => h("div", { class: "card" }, h("h2", {}, title), ...content);
const table = (headers, rows) => h("table", {}, h("tr", {}, headers.map((x) => h("th", { class: x.startsWith("#") ? "num" : "" }, x.replace(/^#/, "")))), rows);

// Jobs that take the ingest lock: only one of them runs at a time.
const LOCK_KINDS = ["ingest", "reindex", "restore", "purge"];

// Why a job that takes the ingest lock cannot start now, or "".
function lockBusy(overview) {
  const holder = (overview.jobs.running || []).find((j) => LOCK_KINDS.includes(j.kind));
  return holder ? "kos " + holder.kind + " is running" : "";
}

// Why a job button is disabled, or "" when it can be pressed.
function jobBlocked(kind, overview) {
  const running = overview.jobs.running || [];
  const same = running.find((j) => j.kind === kind || (LOCK_KINDS.includes(kind) && LOCK_KINDS.includes(j.kind)));
  if (same) return "kos " + same.kind + " is running";
  if (kind === "ingest" || kind === "capture") {
    if (!overview.systemd) return "systemd is not available";
    const unit = overview.units[kind === "ingest" ? "sync" : "capture"];
    const service = unit && unit.service;
    if (!service || !service.installed) return "the unit is not installed (run ./install.sh)";
    if (["active", "activating", "reloading"].includes(service.active_state)) return "already running";
  }
  return "";
}

function jobButtons(overview) {
  return h("div", { class: "actions" }, Object.keys(JOB_INFO).map((kind) => {
    const blocked = jobBlocked(kind, overview);
    return h("button", {
      disabled: Boolean(blocked), title: blocked || "Start " + kind + " now",
      onclick: () => confirmAction("Start " + kind + " now", [h("p", { class: "mono" }, JOB_INFO[kind][0]), h("p", { class: "muted" }, JOB_INFO[kind][1])],
        () => runAction("Start " + kind, "/api/jobs/" + kind, {}, refresh)),
    }, "Run " + kind);
  }));
}

function factButtons(fact) {
  const buttons = [];
  const quote = h("p", {}, "“" + fact.text + "”");
  if (fact.status === "candidate") {
    buttons.push(h("button", { onclick: () => confirmAction("Promote fact #" + fact.id,
      [quote, h("p", { class: "muted" }, "Status candidate → active. Recorded in the fact history as “by dashboard”.")],
      () => runAction("Promote #" + fact.id, "/api/facts/" + fact.id + "/confirm", {}, refresh)) }, "Promote"));
  }
  if (fact.status === "candidate" || fact.status === "active") {
    buttons.push(h("button", { onclick: () => {
      const area = h("textarea", { maxlength: "2000" }, fact.text);
      confirmAction("Supersede fact #" + fact.id, [h("p", { class: "muted" }, "The old fact becomes superseded; the new text becomes an active fact with the same category and scope."), h("label", {}, "New text", area)],
        () => runAction("Supersede #" + fact.id, "/api/facts/" + fact.id + "/supersede", { text: area.value }, refresh));
    } }, fact.status === "candidate" ? "Edit & supersede" : "Supersede"));
    buttons.push(h("button", { class: "danger", onclick: () => {
      const reason = h("input", { maxlength: "500", placeholder: "reason (optional)", class: "full" });
      confirmAction("Retire fact #" + fact.id, [quote, h("p", { class: "muted" }, "The fact stops being recalled. Its history is kept."), reason],
        () => runAction("Retire #" + fact.id, "/api/facts/" + fact.id + "/retire", { reason: reason.value }, refresh));
    } }, "Retire"));
  }
  return h("div", { class: "actions" }, buttons);
}

function sourcesTable(sources, full) {
  const rows = Object.entries(sources).sort().map(([name, s]) => {
    const run = s.last_run || {};
    const stats = run.stats || {};
    const changed = (stats.added || 0) + (stats.updated || 0);
    return h("tr", {},
      h("td", {}, dot(s.state), h("b", {}, name), " ", h("span", { class: "muted" }, s.type),
        run.error ? h("div", { class: "mono err" }, run.error) : null,
        stats.unreadable ? h("div", { class: "warn-text" }, stats.unreadable + " unreadable items (see Logs → journal-sync)") : null,
        stats.incomplete ? h("div", { class: "warn-text" }, stats.incomplete + " documents indexed only in part (see Logs → journal-sync)") : null),
      h("td", { class: "nowrap" }, s.state, " ", run.started_at ? ago(run.started_at) : ""),
      full ? h("td", { class: "num" }, number(s.documents)) : null,
      full ? h("td", { class: "num" }, number(s.chunks)) : null,
      h("td", { class: "num" }, run.status ? h("span", { title: number(stats.unchanged) + " unchanged" }, number(changed) + " / " + number(stats.scanned)) : "-"),
      full ? h("td", { class: "num" }, number(stats.deleted)) : null,
      h("td", { class: "num" }, number(stats.embedded_chunks)),
      h("td", { class: "num" }, stats.seconds !== undefined ? stats.seconds + " s" : "-"));
  });
  const headers = full ? ["Source", "Last run", "#Docs", "#Chunks", "#Changed / scanned", "#Deleted", "#Embedded", "#Duration"]
                       : ["Source", "Last run", "#Changed / scanned", "#Embedded", "#Duration"];
  return rows.length ? table(headers, rows) : h("p", { class: "muted" }, "No sources configured yet.");
}

function factsTable(facts) {
  if (!facts.length) return h("p", { class: "muted" }, "Nothing here.");
  return table(["#", "Fact", "Status", "#Evidence", ""], facts.map((f) => {
    const history = h("div", {});
    return h("tr", {},
      h("td", {}, String(f.id)),
      h("td", {}, f.text, h("div", { class: "muted" }, [f.category, f.scope, f.origin, validityText(f)].filter(Boolean).join(" · ")),
        conflictNotes(f),
        h("button", { onclick: async () => {
          try {
            const data = await getJSON("/api/facts/" + f.id + "/history");
            history.replaceChildren(h("ul", { class: "history" }, data.events.map((e) => h("li", {}, ago(e.at), " ", e.event, " ", h("span", { class: "muted" }, e.detail)))));
          } catch (error) { toast(error.message); }
        } }, "History"), history),
      h("td", {}, pill(f.status)),
      h("td", { class: "num" }, String(f.evidence)),
      h("td", {}, factButtons(f)));
  }));
}

function unitsTable(units) {
  return table(["Unit", "Last", "Result", "Next"], ["sync", "capture", "backup", "mcp"].map((key) => {
    const unit = units[key] || {};
    const service = unit.service;
    const state = service ? (service.active_state === "active" || service.active_state === "activating" ? service.active_state : service.result || service.active_state) : "unknown";
    return h("tr", {}, h("td", { class: "mono" }, unit.unit || key),
      h("td", {}, key === "mcp" ? "-" : ago(unit.last)), h("td", {}, service && !service.installed ? pill("not installed", "") : pill(state)),
      h("td", {}, key === "mcp" ? "-" : (unit.next ? ago(unit.next) : "-")));
  }));
}

// The latest real query embeddings (hooks, MCP, dashboard searches).
function queriesRow(q, row) {
  if (!q || q.state === "unknown") return row("Query embeddings", "", h("span", { class: "muted" }, "none recorded yet"));
  if (q.state === "failing") {
    return row("Query embeddings", "bad", q.failures_in_row + " failed in a row, last ", ago(q.last_error_at), " · searches use keywords only",
      q.last_error ? h("div", { class: "err" }, q.last_error) : null);
  }
  return row("Query embeddings", q.stale ? "" : "ok", "working, last ", ago(q.last_ok_at), q.last_ok_seconds != null ? " in " + q.last_ok_seconds + " s" : "");
}

// The running `kos mcp` servers: one per open agent session plus the HTTP
// one. Those started before the latest code change still run the old code.
function mcpRow(processes, row) {
  if (!processes) return null;
  if (!processes.length) return row("MCP servers", "", h("span", { class: "muted" }, "none running"));
  const stdio = processes.filter((p) => p.transport === "stdio").length;
  const stale = processes.filter((p) => p.older_than_code).length;
  const parts = [processes.length + " running (" + stdio + " agent sessions" + (processes.length > stdio ? ", " + (processes.length - stdio) + " shared" : "") + ")"];
  if (stale) parts.push(h("div", { class: "warn-text" }, stale + " started before the latest code change: restart those sessions (or kos-mcp) to load it"));
  return row("MCP servers", stale ? "warn" : "ok", ...parts);
}

function healthTable(health) {
  const e = health.embedder;
  const fresh = health.published_generation === health.generation;
  const row = (label, status, ...value) => h("tr", {}, h("td", {}, label), h("td", {}, dot(status), ...value));
  return h("table", {},
    row("Embedder", e.reachable === false ? "bad" : "ok", e.model + " · " + e.dimensions + "d", e.reachable === null ? " (no remote service)" : "", e.error ? h("div", { class: "err" }, e.error) : null),
    queriesRow(e.queries, row),
    row("Snapshot", fresh ? "ok" : "warn", "generation " + (health.published_generation ?? "none") + (fresh ? " (fresh)" : " (store at " + health.generation + ")")),
    row("Database", "ok", bytes(health.database_bytes) + " + WAL " + bytes(health.wal_bytes)),
    row("Disk", health.disk_free_bytes / health.disk_total_bytes < 0.05 ? "warn" : "ok", bytes(health.disk_free_bytes) + " free"),
    row("Backup", health.backup.last ? "ok" : "warn", health.backup.last ? ago(health.backup.last) : "none", " · " + health.backup.count + " kept (keep " + health.backup.keep + ")"),
    hooksRow(health.hooks.installed, row),
    row("Hook errors", health.hooks.errors_24h ? "warn" : "ok", health.hooks.errors_24h + " in the last 24 h",
      health.hooks.last_error ? h("span", { class: "muted" }, " \u00B7 last ", ago(health.hooks.last_error)) : null),
    mcpRow(health.mcp_processes, row));
}

// Which agents have the hooks. Not having them is a choice, so it is no
// warning; an agent without a settings file here is left out.
function hooksRow(installed, row) {
  const known = Object.entries(installed).filter(([, state]) => state !== null);
  if (!known.length) return row("Hooks", "", h("span", { class: "muted" }, "no agent settings found"));
  return row("Hooks", "ok", known.map(([client, state]) => h("div", {}, client + ": " + (state ? "installed" : "not installed"),
    state ? null : h("span", { class: "muted" }, " (kos install " + client + ")"))));
}

// The latest documents written to the store: titles and sources only.
function recentTable(documents) {
  if (!documents.length) return h("p", { class: "muted" }, "Nothing indexed yet.");
  return table(["When", "Source", "Title"], documents.map((d) => h("tr", {},
    h("td", { class: "nowrap" }, ago(d.ingested_at)), h("td", {}, pill(d.source, "")), h("td", {}, h("a", { href: "#/documents/" + d.id }, d.title || "(untitled)"), " ", h("span", { class: "muted" }, d.kind)))));
}

function overviewSection(o, candidates) {
  const kpi = (label, value, ...sub) => h("div", { class: "kpi" }, h("span", { class: "muted" }, label), h("b", {}, value), ...sub);
  const status = { ok: "All healthy", warn: "Warnings", bad: "Needs attention" }[o.status.level];
  return [
    h("div", { class: "kpis" },
      kpi("Status", h("span", {}, dot(o.status.level), status), o.status.reasons.length ? h("ul", { class: "reasons" }, o.status.reasons.map((r) => h("li", {}, r))) : null),
      kpi("Documents", number(o.totals.documents), h("span", { class: "muted" }, number(o.totals.chunk_links) + " links")),
      kpi("Chunks", number(o.totals.chunks), h("span", { class: "muted" }, "generation " + o.health.generation)),
      kpi("Live facts", number(o.totals.live_facts), h("span", { class: "muted" }, o.candidates + " candidates")),
      kpi("Database", bytes(o.health.database_bytes), h("span", { class: "muted" }, bytes(o.health.disk_free_bytes) + " free")),
      kpi("Last backup", o.health.backup.last ? ago(o.health.backup.last) : "none", h("span", { class: "muted" }, o.health.backup.count + " kept"))),
    h("div", { class: "grid" },
      h("div", {}, card("Sources", sourcesTable(o.sources, false)), card("Recently indexed", recentTable(o.recent_documents)),
        card("Candidate facts to review", factsTable(candidates))),
      h("div", {}, o.review_open ? card("Review", h("p", {}, number(o.review_open) + (o.review_open === 1 ? " proposal waits" : " proposals wait") + " for a decision. ", h("a", { href: "#/review" }, "Open the queue"))) : null,
        card("Actions", jobButtons(o)), card("Timers", unitsTable(o.units)), card("Health", healthTable(o.health)))),
  ];
}

function duplicatesSection(report, near, loadNear) {
  const docs = report.identical_documents.map((g) => h("tr", {}, h("td", { class: "num" }, String(g.copies)), h("td", {}, g.documents.map((d) => h("div", {}, pill(d.source, ""), " ", d.title || d.uri)))));
  const shared = report.shared_chunks.map((c) => h("tr", {}, h("td", { class: "num" }, String(c.chunk_id)), h("td", {}, c.documents.map((d) => h("div", {}, pill(d.source, ""), " ", d.title)))));
  const nearRows = (report.near_duplicates || []).map((p) => h("tr", {}, h("td", { class: "num" }, String(p.score)), h("td", {}, p.documents.map((side) => h("div", {}, side.join(" | "))))));
  return [
    card("Identical documents", docs.length ? table(["#Copies", "Documents"], docs) : h("p", { class: "muted" }, "None.")),
    card("Chunks shared by several documents", shared.length ? table(["#Chunk", "Documents"], shared) : h("p", { class: "muted" }, "None.")),
    card("Near duplicates", near ? (nearRows.length ? table(["#Score", "Documents"], nearRows) : h("p", { class: "muted" }, "None above 0.95."))
      : h("div", {}, h("p", { class: "muted" }, "Comparing every chunk with every other takes a while on a large store."), h("button", { onclick: loadNear }, "Compute near duplicates"))),
  ];
}
