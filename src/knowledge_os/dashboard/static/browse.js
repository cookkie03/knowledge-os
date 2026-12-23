// Dashboard v2 sections: Search, Documents and the document page
// (docs/specs/dashboard-v2.md). Each renderer fetches its own data and keeps
// its filters in the shared `view` object of app.js, so a redraw after a live
// update keeps what the owner typed. All server text enters through h().
"use strict";

const CONTEXT_CHARS = 300;

// Keep only the end (or the start) of a long neighbouring chunk, so a hit
// stays readable; the whole text is one click away on the document page.
function clip(text, keepEnd) {
  if (text.length <= CONTEXT_CHARS) return text;
  return keepEnd ? "…" + text.slice(-CONTEXT_CHARS) : text.slice(0, CONTEXT_CHARS) + "…";
}

// Facets change only when documents are indexed; keep them for a minute so a
// redraw of the search page does not ask the server again each time.
let facetCache = { at: 0, value: null };
async function documentFacets() {
  if (!facetCache.value || Date.now() - facetCache.at > 60000) {
    facetCache = { at: Date.now(), value: await getJSON("/api/documents/facets") };
  }
  return facetCache.value;
}

const docLink = (id, label) => h("a", { href: "#/documents/" + id }, label || "(untitled)");

// Options of a filter menu from the facets endpoint, with an "all" entry.
function facetSelect(entries, selected, label, onchange) {
  return h("select", { "aria-label": label, onchange: (event) => onchange(event.target.value) },
    h("option", { value: "" }, "all " + label),
    entries.map((e) => h("option", { value: e.name, selected: e.name === selected }, e.name + " (" + number(e.documents) + ")")));
}

// --- Search -------------------------------------------------------------------

// One search hit: where it comes from, its score, and its text between the
// neighbouring chunks of the same document (shown lighter).
function hitCard(hit) {
  const first = hit.sources[0];
  const others = hit.sources.slice(1);
  return h("div", { class: "hit" },
    h("div", { class: "hit-head" }, docLink(first.document_id, first.title), " ", pill(first.source, ""), " ",
      h("span", { class: "muted" }, first.kind, " · "), first.date ? ago(first.date) : null,
      h("span", { class: "muted score", title: "score" }, String(hit.score))),
    h("div", { class: "hit-text" },
      hit.context_before ? h("span", { class: "context" }, clip(hit.context_before, true) + "\n\n") : null,
      h("mark", {}, hit.text),
      hit.context_after ? h("span", { class: "context" }, "\n\n" + clip(hit.context_after, false)) : null),
    others.length ? h("div", { class: "muted" }, "Also in: ", others.map((s, i) => [i ? ", " : "", docLink(s.document_id, s.title)])) : null);
}

// Diagnostics of the search just run (spec v4 section 4): where the time
// went, how much was searched, and why each hit ranks where it does. They
// come with this answer only; nothing is kept after the page moves on.
function diagnosticsCard(d, open) {
  const ms = (value) => (value < 10 ? value.toFixed(1) : Math.round(value)) + " ms";
  const stages = d.stages.map((s) => h("tr", {}, h("td", {}, s.name),
    h("td", {}, h("progress", { value: String(s.ms), max: String(Math.max(d.total_ms, 0.01)), class: "full" })),
    h("td", { class: "num" }, ms(s.ms))));
  const hits = d.hits.map((x) => h("tr", {}, h("td", { class: "num" }, String(x.rank)), h("td", { class: "num mono" }, String(x.chunk_id)),
    h("td", { class: "num" }, String(x.score)), h("td", { class: "num" }, x.dense_score === null ? "-" : String(x.dense_score)),
    h("td", {}, x.boosted ? pill("identifier boost", "warn") : ""), h("td", { class: "num" }, String(x.documents))));
  const size = [d.mode + (d.fallback ? " (fallback)" : ""), ms(d.total_ms) + " in all",
    d.searched_chunks === null ? null : number(d.searched_chunks) + " chunks searched",
    d.mode === "semantic" ? number(d.candidates) + " nearest considered" : null,
    d.identifiers.length ? "identifiers: " + d.identifiers.join(", ") : null].filter(Boolean).join(" · ");
  const details = h("details", { class: "card", open: open,
    ontoggle: (event) => { view.search.diagnostics = event.target.open; } },
    h("summary", {}, h("strong", {}, "Diagnostics"), h("span", { class: "muted" }, " · " + size)),
    table(["Stage", "", "#Time"], stages),
    d.hits.length ? table(["#Rank", "#Chunk", "#Score", "#Dense score", "", "#Documents"], hits) : null,
    h("p", { class: "muted" }, "Score = dense (cosine) score, plus the identifier boost when the chunk contains an identifier of the query, plus the title boost for query words found in the title. ",
      "Keyword scores are BM25. Nothing here is stored."));
  return details;
}

async function searchSection(view) {
  const state = view.search;
  const facets = await documentFacets();
  const input = h("input", { type: "search", value: state.q, placeholder: "Search your knowledge base", maxlength: "500", class: "grow", autofocus: !state.result });
  // Each search gets a number; a reply that arrives after a newer search
  // started is dropped, so a slow answer never replaces a newer one.
  const run = async (event) => {
    if (event) event.preventDefault();
    state.q = input.value;
    if (!state.q.trim()) return;
    state.result = null;
    state.error = "";
    state.loading = true;
    const ticket = (state.ticket || 0) + 1;
    state.ticket = ticket;
    refresh();
    const params = new URLSearchParams({ q: state.q, mode: state.mode });
    if (state.source) params.append("source", state.source);
    if (state.kind) params.append("kind", state.kind);
    let result = null;
    let message = "";
    try { result = await getJSON("/api/search?" + params); } catch (error) { message = error.message; }
    if (ticket !== state.ticket) return;
    state.result = result;
    state.error = message;
    state.loading = false;
    refresh();
  };
  const modes = ["semantic", "keyword"].map((mode) => h("button", { type: "button", class: state.mode === mode ? "on" : "",
    onclick: () => { state.mode = mode; if (state.q.trim()) run(); else refresh(); } }, mode));
  const form = h("form", { class: "toolbar", onsubmit: run }, input, h("button", { class: "primary", type: "submit" }, "Search"), ...modes,
    facetSelect(facets.sources, state.source, "sources", (value) => { state.source = value; if (state.q.trim()) run(); }),
    facetSelect(facets.kinds, state.kind, "kinds", (value) => { state.kind = value; if (state.q.trim()) run(); }));
  const nodes = [h("div", { class: "card" }, h("h2", {}, "Search"), form)];
  const embedding = view.embedding;
  if (state.mode === "semantic" && embedding && embedding.level !== "ok" && embedding.level !== "unknown" && !state.result) {
    nodes.push(h("div", { class: "card notice" }, embedding.message + ". A semantic search will fall back to keywords."));
  }
  if (state.loading) nodes.push(h("p", { class: "muted" }, "Searching..."));
  if (state.error) nodes.push(h("div", { class: "card" }, h("p", { class: "err" }, state.error)));
  const result = state.result;
  if (result) {
    if (result.notice) nodes.push(h("div", { class: "card notice" + (result.fallback ? " banner" : "") }, (result.fallback ? "\u26A0 " : "") + result.notice));
    if (result.facts.length) nodes.push(card("Facts that mention it", factsTable(result.facts)));
    nodes.push(h("div", { class: "card" }, h("h2", {}, result.hits.length + (result.hits.length === 1 ? " passage · " : " passages · ") + result.mode,
      result.fallback ? pill("fallback: no embeddings", "warn") : null),
      result.hits.length ? result.hits.map(hitCard) : h("p", { class: "muted" }, "Nothing found.")));
    if (result.diagnostics) nodes.push(diagnosticsCard(result.diagnostics, Boolean(state.diagnostics)));
  }
  return nodes;
}

// --- Documents ----------------------------------------------------------------

async function documentsSection(view) {
  const state = view.docs;
  const params = new URLSearchParams({ sort: state.sort, offset: String(state.offset), limit: "50" });
  if (state.source) params.append("source", state.source);
  if (state.kind) params.append("kind", state.kind);
  if (state.title) params.append("title", state.title);
  if (state.since) params.append("since", state.since);
  const [facets, page] = await Promise.all([documentFacets(), getJSON("/api/documents?" + params)]);
  const change = (key) => (value) => { state[key] = value; state.offset = 0; refresh(); };
  const title = h("input", { type: "search", value: state.title, placeholder: "title contains", maxlength: "200" });
  const since = h("input", { type: "date", value: state.since, title: "updated since" });
  const filters = h("form", { class: "toolbar", onsubmit: (event) => { event.preventDefault(); state.title = title.value; state.since = since.value; state.offset = 0; refresh(); } },
    facetSelect(facets.sources, state.source, "sources", change("source")),
    facetSelect(facets.kinds, state.kind, "kinds", change("kind")),
    title, since, h("button", { type: "submit" }, "Filter"),
    h("select", { "aria-label": "sort", onchange: (event) => change("sort")(event.target.value) },
      [["updated", "newest first"], ["ingested", "recently indexed"], ["title", "by title"]].map(([value, label]) =>
        h("option", { value, selected: value === state.sort }, label))));
  const rows = page.documents.map((d) => h("tr", {},
    h("td", {}, docLink(d.id, d.title), h("div", { class: "muted mono" }, d.uri)),
    h("td", {}, pill(d.source, "")), h("td", {}, d.kind),
    h("td", { class: "nowrap" }, ago(d.updated_at || d.created_at || d.ingested_at)),
    h("td", { class: "num" }, number(d.chunks))));
  const last = Math.min(page.offset + page.documents.length, page.total);
  const pager = h("div", { class: "toolbar" },
    h("button", { disabled: page.offset === 0, onclick: () => { state.offset = Math.max(0, page.offset - page.limit); refresh(); } }, "Previous"),
    h("span", { class: "muted" }, page.total ? (page.offset + 1) + "–" + last + " of " + number(page.total) : "0 documents"),
    h("button", { disabled: last >= page.total, onclick: () => { state.offset = page.offset + page.limit; refresh(); } }, "Next"));
  return [h("div", { class: "card" }, h("h2", {}, "Documents", filters),
    rows.length ? table(["Title", "Source", "Kind", "Date", "#Chunks"], rows) : h("p", { class: "muted" }, "No document matches."), pager)];
}

// --- Document page --------------------------------------------------------------

async function documentPage(id) {
  const doc = await getJSON("/api/documents/" + id);
  const text = h("pre", { class: "doc-text" }, doc.text);
  const more = h("div", {});
  // Append the next page of text while the server reports one.
  const addMore = (next) => {
    if (next === null) { more.replaceChildren(); return; }
    more.replaceChildren(h("button", { onclick: async () => {
      try {
        const page = await getJSON("/api/documents/" + id + "?offset=" + next);
        text.append(page.text);
        addMore(page.next_offset);
      } catch (error) { toast(error.message); }
    } }, "Load more (" + number(doc.total_chars - next) + " characters left)"));
  };
  addMore(doc.next_offset);
  const meta = (label, value) => h("tr", {}, h("td", { class: "muted" }, label), h("td", {}, value));
  const shared = doc.shared.map((d) => h("tr", {}, h("td", {}, docLink(d.id, d.title)), h("td", {}, pill(d.source, "")),
    h("td", { class: "num" }, number(d.shared_chunks))));
  return [
    h("p", {}, h("a", { href: "#/documents" }, "← Documents")),
    h("div", { class: "card" }, h("h2", {}, doc.title || "(untitled)"),
      h("table", {}, meta("Source", pill(doc.source, "")), meta("Kind", doc.kind), meta("URI", h("span", { class: "mono" }, doc.uri)),
        meta("Created", ago(doc.created_at)), meta("Updated", ago(doc.updated_at)),
        meta("Size", number(doc.chunks) + " chunks · " + number(doc.total_chars) + " characters"))),
    card("Shares text with", shared.length ? table(["Document", "Source", "#Shared chunks"], shared)
      : h("p", { class: "muted" }, "No other document contains these chunks.")),
    card("Text", text, more),
  ];
}
