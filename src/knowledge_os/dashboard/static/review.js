// Review section (docs/specs/dashboard-v4.md section 6): the proposals the
// nightly cycle opened for conflicts between facts (ADR 11). Decisions go
// through the same code as `kos review`; the dialogs here ask for the
// confirmation the server also demands. Contested facts are marked in the
// Facts list with both sides. All server text enters through h().
"use strict";

const REVIEW_STATUSES = ["open", "accepted", "rejected", "obsolete", "all"];

// "valid from X to Y" for a fact that has dates, else nothing.
function validityText(fact) {
  if (!fact.valid_from && !fact.valid_to) return null;
  return "valid " + (fact.valid_from ? "from " + fact.valid_from : "") + (fact.valid_to ? " until " + fact.valid_to : "");
}

// One fact of a conflict: its text and where it comes from.
function factSide(label, fact, evidence) {
  if (!fact) return h("div", { class: "fact-side" }, h("b", {}, label), h("p", { class: "muted" }, "(none)"));
  const proof = evidence ? evidence.origin + (evidence.confirmed ? ", confirmed" : ", not confirmed") : fact.origin;
  return h("div", { class: "fact-side" },
    h("b", {}, label + " · fact #" + fact.id + " "), pill(fact.status),
    h("p", {}, "“" + fact.text + "”"),
    h("div", { class: "muted" }, [proof, "recorded ", ago(fact.created_at), validityText(fact)].filter(Boolean).map((part, i) => [i ? " · " : "", part])));
}

// The conflicts of a contested fact, with the fact on the other side. Shown
// in the Facts list under the fact text.
function conflictNotes(fact) {
  if (!fact.contested) return null;
  return h("div", { class: "conflicts" }, pill("contested", "warn"), " ",
    fact.conflicts.map((c) => h("div", { class: "conflict" },
      h("span", { class: "muted" }, c.kind + " · " + c.reason + " "),
      h("div", {}, "against fact #" + c.fact.id + ": “" + c.fact.text + "”"),
      h("div", { class: "muted" }, [c.fact.origin, c.fact.status, "recorded ", ago(c.fact.created_at), validityText(c.fact)].filter(Boolean).map((part, i) => [i ? " · " : "", part])),
      h("a", { href: "#/review" }, "proposal #" + c.proposal))));
}

// What a resolution would do to these two facts, in words, for the dialog.
function outcomeText(p, resolution) {
  const older = "fact #" + p.older.id, newer = "fact #" + p.newer.id;
  return {
    "supersede": newer + " replaces " + older + ": " + older + " becomes superseded" + (p.newer.status === "candidate" ? " and " + newer + " becomes active" : "") + ".",
    "keep-both": "Neither fact is withdrawn: both keep their status. With a date, " + older + " ends and " + newer + " starts that day.",
    "retire-older": older + " is withdrawn and stops being recalled.",
    "retire-newer": newer + " is withdrawn and stops being recalled.",
    "duplicate": newer + " is merged into " + older + ", which keeps its evidence.",
  }[resolution] || "Choose what to do.";
}

// Accept: pick a resolution (the suggested one is preselected), see exactly
// what it does, optionally give the date of the change.
function acceptDialog(p, data) {
  const choose = h("select", { class: "full", "aria-label": "resolution" },
    h("option", { value: "" }, "choose…"),
    Object.entries(data.resolutions).map(([key, text]) => h("option", { value: key, selected: key === p.resolution, title: text }, key)));
  const date = h("input", { placeholder: "YYYY-MM-DD (optional)", class: "full", maxlength: "10" });
  const effect = h("p", {}, outcomeText(p, p.resolution));
  const warn = h("p", { class: "warn-text" });
  const update = () => {
    effect.textContent = outcomeText(p, choose.value);
    warn.textContent = data.confirm_for.includes(choose.value) ? "This withdraws or replaces a fact. It is kept in the fact history, and recorded as decided by the dashboard." : "";
  };
  choose.addEventListener("change", update);
  update();
  confirmAction("Accept proposal #" + p.id, [factSide("Older", p.older), factSide("Newer", p.newer),
    h("label", {}, "Resolution", choose), effect, warn,
    h("label", {}, "Date of the change, for supersede and keep-both", date)],
  () => {
    if (!choose.value) { toast("Accept: choose a resolution"); return; }
    const body = { resolution: choose.value, confirmed: true };
    if (date.value.trim()) body.date = date.value.trim();
    runAction("Accept #" + p.id, "/api/review/" + p.id + "/accept", body, refresh);
  });
}

// Reject: there is no conflict. The pair is not proposed again.
function rejectDialog(p) {
  const reason = h("input", { maxlength: "500", placeholder: "reason (optional)", class: "full" });
  confirmAction("Reject proposal #" + p.id, [h("p", { class: "muted" }, "No fact changes. The two facts are not proposed again."), reason],
    () => runAction("Reject #" + p.id, "/api/review/" + p.id + "/reject", { reason: reason.value }, refresh));
}

// One proposal: why it exists, both facts, any model opinion and its buttons.
function proposalCard(p, data) {
  const byId = {};
  (p.evidence || []).forEach((e) => { byId[e.fact_id] = e; });
  const opinion = p.payload && p.payload.opinion
    ? h("p", {}, h("b", {}, "Model opinion"), p.model ? " (" + p.model + ")" : "", ": " + p.payload.opinion,
      p.payload.rule_resolution ? h("span", { class: "muted" }, " · the rules suggested " + p.payload.rule_resolution) : null) : null;
  const closed = p.status !== "open"
    ? h("p", { class: "muted" }, p.status, " by ", p.decided_by || "?", " ", p.decided_at ? ago(p.decided_at) : "", p.decision ? " · " + p.decision : "") : null;
  return h("div", { class: "card" },
    h("h2", {}, "#" + p.id + " ", pill(p.kind, "warn"), " ", pill(p.status), p.score != null ? h("span", { class: "muted" }, " similarity " + p.score) : null),
    h("p", {}, p.reason || "(no reason recorded)"),
    h("div", { class: "sides" }, factSide("Older", p.older, byId[p.fact_id]), factSide("Newer", p.newer, byId[p.other_id])),
    opinion,
    p.status === "open"
      ? h("div", { class: "actions" },
        h("button", { class: "primary", onclick: () => acceptDialog(p, data) }, "Accept…" + (p.resolution ? " (suggested: " + p.resolution + ")" : "")),
        h("button", { onclick: () => rejectDialog(p) }, "Reject…"))
      : closed);
}

async function reviewSection(view) {
  const status = view.reviewStatus || "open";
  const data = await getJSON("/api/review?status=" + status);
  const filters = h("div", { class: "toolbar" }, REVIEW_STATUSES.map((name) =>
    h("button", { class: status === name ? "on" : "", onclick: () => { view.reviewStatus = name; refresh(); } },
      name + (name === "all" ? "" : " (" + number(data.counts[name]) + ")"))));
  const nodes = [h("div", { class: "card" }, h("h2", {}, "Review", filters),
    h("p", { class: "muted" }, "The nightly cycle compares facts and cannot decide some conflicts by itself. Each proposal names both facts; "
      + "accepting one applies a resolution (the same as kos review), rejecting it changes no fact. Until it is decided, both facts show as contested.")) ];
  if (!data.proposals.length) nodes.push(h("div", { class: "card" }, h("p", { class: "muted" }, status === "open" ? "Nothing to review." : "No proposals here.")));
  return nodes.concat(data.proposals.map((p) => proposalCard(p, data)));
}

// The number of open proposals, in the side bar.
async function loadReviewBadge() {
  const badge = document.getElementById("review-count");
  if (!badge) return;
  try {
    const open = (await getJSON("/api/review?limit=1")).counts.open;
    badge.textContent = open ? String(open) : "";
  } catch (error) { badge.textContent = ""; }
}
