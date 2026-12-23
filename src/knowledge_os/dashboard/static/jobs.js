// Jobs section (ADR 7): running jobs with progress and Cancel, the job
// history with Retry, the start buttons (including reindex) and the backups
// with restore (ADR 8).
"use strict";

const JOB_FILTERS = ["all", "running", "failed", "cancelled", "lost", "ok"];

// "ingest notes --force" from a job row.
function jobCommand(job) {
  return [job.kind].concat(job.args || []).join(" ");
}

// Seconds between two ISO times (or until now), as "3 s", "4 min", "2 h".
function duration(start, end) {
  if (!start) return "-";
  const seconds = Math.max(0, Math.round(((end ? new Date(end) : new Date()) - new Date(start)) / 1000));
  if (seconds < 60) return seconds + " s";
  if (seconds < 3600) return Math.round(seconds / 60) + " min";
  return (seconds / 3600).toFixed(1) + " h";
}

// A progress bar with "done / total", or just the stage when there is no total.
function progressBar(job) {
  // A <progress> element: inline styles are refused by the page's CSP.
  const bar = job.total > 0 ? h("progress", { max: String(job.total), value: String(Math.min(job.done, job.total)) }) : null;
  const count = job.total > 0 ? " · " + number(job.done) + " / " + number(job.total) : "";
  return h("div", {}, job.waiting ? pill("waiting", "warn") : null, bar, h("span", { class: "muted" }, (job.stage || "starting") + count));
}

function cancelButton(job) {
  const how = job.kind === "folder-sync" ? "The page that is sending stops. Nothing changes in the index, and the next sync continues from here." : job.origin === "systemd" ? "Stops the systemd unit running it." : "Sends it SIGTERM: the current transaction rolls back; what was already written stays.";
  return h("button", { class: "danger", onclick: () => confirmAction("Cancel job #" + job.id,
    [h("p", { class: "mono" }, "kos " + jobCommand(job)), h("p", { class: "muted" }, how)],
    () => runAction("Cancel #" + job.id, "/api/jobs/" + job.id + "/cancel", {}, refresh)) }, "Cancel");
}

function retryButton(job) {
  return h("button", { onclick: () => confirmAction("Retry job #" + job.id,
    [h("p", { class: "mono" }, "kos " + jobCommand(job)), h("p", { class: "muted" }, "Starts the same command again as a new job.")],
    () => runAction("Retry #" + job.id, "/api/jobs/" + job.id + "/retry", {}, refresh)) }, "Retry");
}

function runningTable(jobs) {
  if (!jobs.length) return h("p", { class: "muted" }, "Nothing is running.");
  return table(["#", "Job", "Origin", "Started", "Progress", ""], jobs.map((j) => h("tr", {},
    h("td", {}, String(j.id)), h("td", { class: "mono" }, jobCommand(j)), h("td", {}, pill(j.origin, "")),
    h("td", { class: "nowrap" }, ago(j.started_at)), h("td", { class: "grow" }, progressBar(j)), h("td", {}, cancelButton(j)))));
}

function historyTable(jobs) {
  if (!jobs.length) return h("p", { class: "muted" }, "No jobs recorded yet.");
  return table(["#", "Job", "Origin", "Started", "#Took", "Status", "Result", ""], jobs.map((j) => h("tr", {},
    h("td", {}, String(j.id)), h("td", { class: "mono" }, jobCommand(j)), h("td", {}, pill(j.origin, "")),
    h("td", { class: "nowrap" }, ago(j.started_at)), h("td", { class: "num" }, duration(j.started_at, j.finished_at)),
    h("td", {}, pill(j.status)),
    h("td", {}, j.status === "running" ? progressBar(j) : j.summary, j.error ? h("div", { class: "mono err" }, j.error.slice(-400)) : null),
    h("td", {}, j.status === "running" ? cancelButton(j) : j.kind !== "folder-sync" && ["failed", "cancelled", "lost"].includes(j.status) ? retryButton(j) : null))));
}

// Reindex asks for confirmation with what it will cost (spec v3 section 5).
function reindexButton(o) {
  const blocked = jobBlocked("reindex", o);
  const e = o.health.embedder;
  return h("button", { disabled: Boolean(blocked), title: blocked || "Re-embed everything", onclick: () => confirmAction("Re-embed everything",
    [h("p", {}, "Index built with ", h("b", {}, o.health.index_model || "unknown"), "; configured model ", h("b", {}, e.model + " (" + e.dimensions + "d)"), "."),
     h("p", {}, number(o.totals.chunks) + " chunks and " + number(o.totals.live_facts) + " facts will be embedded again."),
     h("p", { class: "muted" }, "Search quality drops until it finishes, and ingest cannot run meanwhile (it holds the ingest lock). It can be cancelled.")],
    () => runAction("Start reindex", "/api/jobs/reindex", {}, refresh)) }, "Reindex");
}

function backupsTable(backups, o) {
  if (!backups.length) return h("p", { class: "muted" }, "No backups yet. Run backup to make one.");
  return table(["Backup", "When", "#Size", ""], backups.map((b) => {
    const details = h("div", {});
    return h("tr", {},
      h("td", { class: "mono" }, b.name, details), h("td", { class: "nowrap" }, ago(b.modified)), h("td", { class: "num" }, bytes(b.bytes)),
      h("td", {}, h("div", { class: "actions" },
        h("button", { onclick: async () => {
          try {
            const d = await getJSON("/api/backups/" + encodeURIComponent(b.name));
            details.replaceChildren(h("div", { class: "muted" }, number(d.totals.documents) + " documents · " + number(d.totals.chunks) + " chunks · " +
              number(d.totals.live_facts) + " facts · " + (d.embedding_model || "no model") + " · schema " + d.schema_version));
          } catch (error) { toast(error.message); }
        } }, "Details"),
        h("button", { class: "danger", disabled: Boolean(jobBlocked("restore", o)), title: jobBlocked("restore", o) || "Restore this backup",
          onclick: () => restoreDialog(b, o) }, "Restore"))));
  }));
}

// Restore shows the backup next to the live database and asks the owner to
// type "restore" (ADR 8).
async function restoreDialog(backup, o) {
  let details;
  try { details = await getJSON("/api/backups/" + encodeURIComponent(backup.name)); } catch (error) { toast(error.message); return; }
  const typed = h("input", { placeholder: "type restore", autocomplete: "off", class: "full" });
  const row = (label, t) => h("tr", {}, h("td", {}, label), h("td", { class: "num" }, number(t.documents)), h("td", { class: "num" }, number(t.chunks)), h("td", { class: "num" }, number(t.live_facts)));
  confirmAction("Restore " + backup.name, [
    h("p", {}, "The live database is replaced by this backup from ", ago(backup.modified), "."),
    table(["", "#Documents", "#Chunks", "#Facts"], [row("Backup", details.totals), row("Live now", o.totals)]),
    h("p", { class: "muted" }, "Everything indexed or remembered since then is gone. A safety copy pre-restore-<time>.db is written first, so this can be undone by restoring that copy. The job history is kept."),
    h("label", {}, "Type restore to confirm", typed)],
  () => {
    if (typed.value.trim() !== "restore") { toast("Restore: not confirmed"); return; }
    runAction("Restore", "/api/jobs/restore", { backup: backup.name }, refresh);
  });
}

async function jobsSection(view) {
  const filter = view.jobFilter || "all";
  const query = filter === "all" ? "" : "status=" + filter + "&";
  const [o, data, backups, log] = await Promise.all([getJSON("/api/overview"), getJSON("/api/jobs?" + query + "limit=100"),
    getJSON("/api/backups"), getJSON("/api/logs/dashboard-jobs?lines=100")]);
  const filters = h("div", { class: "toolbar" }, JOB_FILTERS.map((status) =>
    h("button", { class: filter === status ? "on" : "", onclick: () => { view.jobFilter = status; refresh(); } }, status)));
  return [
    card("Running", runningTable(o.jobs.running)),
    card("Start a job", h("div", { class: "actions" }, jobButtons(o), reindexButton(o))),
    h("div", { class: "card" }, h("h2", {}, "History", filters), historyTable(data.jobs)),
    card("Backups", backupsTable(backups.backups, o)),
    card("Timers", unitsTable(o.units)),
    card("dashboard-jobs.log", h("pre", { class: "log mono" }, log.lines.join("\n") || "(empty)")),
  ];
}
