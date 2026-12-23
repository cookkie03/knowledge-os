// Sources section (ADR 9): the list with Run now, Edit, Enable/Disable and
// Remove, and the Add/Edit form built from /api/source-types. Secrets are
// sent once and never shown again; exports are uploaded; folders are picked
// with a browser of the server's folders.
"use strict";

const UPLOAD_TYPES = ["chatgpt-export", "claude-export", "jsonl"];

// The open form, if any: {mode: "add"|"edit", type, name, values, errors}.
// While it is open, live updates do not redraw this section (app.js).
let sourceForm = null;
let sourceTypes = null;
let uploadFolder = "";

async function loadTypes() {
  if (!sourceTypes) {
    const data = await getJSON("/api/source-types");
    sourceTypes = data.types;
    uploadFolder = data.upload_folder;
  }
  return sourceTypes;
}

function typeInfo(name) {
  return (sourceTypes || []).find((t) => t.type === name) || { label: name, help: "", fields: [] };
}

// Settings value -> text shown in an input.
function asText(field, value) {
  if (value === undefined || value === null) return "";
  if (Array.isArray(value)) return value.join(", ");
  return String(value);
}

// One form field, built from its description. Returns {node, read}: read()
// gives the value to send, or undefined to leave the setting out.
function fieldWidget(field, value, state) {
  const error = state.errors[field.name];
  const help = field.help ? h("div", { class: "muted small" }, field.help) : null;
  const wrap = (input, read) => ({ read, node: h("div", { class: "field" },
    h("label", {}, field.label + (field.required ? " *" : "")), input, help, error ? h("div", { class: "err small" }, error) : null) });

  if (field.locked) {
    // Set in config.toml only (the server refuses it from a form): shown, not editable.
    return wrap(h("div", { class: "mono muted" }, value === undefined ? "(not set)" : asText(field, value)), () => undefined);
  }
  if (field.kind === "secret") {
    const present = value && value.present;
    const input = h("input", { type: "password", autocomplete: "off", placeholder: present ? "saved · paste a new one to replace it" : "paste it here" });
    return wrap(h("div", {}, input, present ? h("span", { class: "ok-text" }, " ✓ saved") : null), () => (input.value.trim() ? { secret: input.value.trim() } : undefined));
  }
  if (field.kind === "flag") {
    const select = h("select", {}, [["", "default" + (field.default !== undefined ? " (" + (field.default ? "yes" : "no") + ")" : "")], ["yes", "yes"], ["no", "no"]].map(([v, label]) =>
      h("option", { value: v, selected: v === (value === true ? "yes" : value === false ? "no" : "") }, label)));
    return wrap(select, () => (select.value === "" ? undefined : select.value === "yes"));
  }
  if (field.kind === "number") {
    const input = h("input", { type: "number", min: "0", step: "1", value: asText(field, value), placeholder: asText(field, field.default) });
    return wrap(input, () => (input.value === "" ? undefined : Number(input.value)));
  }
  if (field.kind === "paths") {
    const list = h("div", {});
    const addRow = (text) => {
      const input = h("input", { value: text || "", class: "grow", placeholder: "/path/to/folder or a pattern" });
      const row = h("div", { class: "toolbar row" }, input,
        h("button", { type: "button", onclick: () => pickFolder(input.value, (path) => { input.value = path; }) }, "Browse…"),
        h("button", { type: "button", title: "Remove", onclick: () => row.remove() }, "✕"));
      list.append(row);
    };
    const start = Array.isArray(value) && value.length ? value : (field.default || [""]);
    start.forEach(addRow);
    const node = h("div", {}, list, h("button", { type: "button", onclick: () => addRow("") }, "+ Add folder"));
    return wrap(node, () => {
      const paths = Array.from(list.querySelectorAll("input")).map((i) => i.value.trim()).filter(Boolean);
      return paths.length ? paths : undefined;
    });
  }
  if (field.kind === "list") {
    const input = h("input", { value: asText(field, value), placeholder: field.default ? asText(field, field.default) : "comma separated", class: "wide" });
    return wrap(input, () => {
      const items = input.value.split(",").map((x) => x.trim()).filter(Boolean);
      return items.length ? items : undefined;
    });
  }
  // path and text
  const input = h("input", { value: asText(field, value), placeholder: asText(field, field.default), class: "wide" });
  const extra = [];
  if (field.kind === "path" && field.name === "mirror") {
    extra.push(h("button", { type: "button", onclick: () => pickFolder(input.value, (path) => { input.value = path; }) }, "Browse…"));
  }
  if (field.name === "remote" && state.type === "gdrive") {
    input.setAttribute("list", "rclone-remotes");
    extra.push(h("datalist", { id: "rclone-remotes" }, (state.remotes || []).map((r) => h("option", { value: r }))));
    if (state.remotesInstalled === false) extra.push(h("div", { class: "warn-text small" }, "rclone is not installed on this machine."));
  }
  if (field.name === "path" && UPLOAD_TYPES.includes(state.type)) {
    state.file = h("input", { type: "file", accept: state.type === "jsonl" ? ".jsonl" : ".zip,.json" });
    extra.push(h("div", { class: "small" }, "or upload it: ", state.file));
  }
  return wrap(h("div", { class: "toolbar" }, input, extra), () => (input.value.trim() ? input.value.trim() : undefined));
}

// The folder browser: lists the server's folders under the allowed roots.
function pickFolder(start, onPick) {
  const body = h("div", { class: "picker" });
  let current = null;
  const open = async (path) => {
    try {
      const data = await getJSON("/api/folders" + (path ? "?path=" + encodeURIComponent(path) : ""));
      current = data.path;
      body.replaceChildren(
        h("p", { class: "mono" }, data.path || "Allowed folders"),
        data.parent || data.path ? h("button", { type: "button", onclick: () => open(data.parent) }, "↑ Up") : null,
        h("ul", { class: "folders" }, data.folders.map((f) => h("li", {}, h("a", { href: "#", onclick: (event) => { event.preventDefault(); open(f.path); } }, "📁 " + f.name)))),
        data.folders.length ? null : h("p", { class: "muted" }, "No sub-folders."));
    } catch (error) {
      if (path) { open(null); return; }
      body.replaceChildren(h("p", { class: "err" }, error.message));
    }
  };
  open(start && start.startsWith("/") ? start : null);
  confirmAction("Choose a folder", body, () => { if (current) onPick(current); });
  document.getElementById("confirm-ok").textContent = "Use this folder";
}

// Upload a file to a source with progress in the toast.
function uploadExport(name, file) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("PUT", "/api/uploads/" + encodeURIComponent(name) + "?filename=" + encodeURIComponent(file.name));
    request.setRequestHeader("Content-Type", "application/octet-stream");
    request.setRequestHeader("X-KOS-CSRF", CSRF);
    request.upload.onprogress = (event) => { if (event.lengthComputable) toast("Uploading " + file.name + ": " + Math.round(100 * event.loaded / event.total) + "%"); };
    request.onload = () => {
      let body = {};
      try { body = JSON.parse(request.responseText); } catch (error) { /* not JSON */ }
      if (request.status === 200) resolve(body); else reject(new Error(body.error || "upload failed with " + request.status));
    };
    request.onerror = () => reject(new Error("upload failed: connection error"));
    request.send(file);
  });
}

// Send the form: settings first, then any secret, then any upload.
async function saveSource(state, widgets, nameInput) {
  const settings = {};
  const secrets = {};
  for (const [name, widget] of Object.entries(widgets)) {
    const value = widget.read();
    if (value === undefined) continue;
    if (value && value.secret !== undefined) secrets[name] = value.secret;
    else settings[name] = value;
  }
  const file = state.file && state.file.files[0];
  const name = state.mode === "add" ? nameInput.value.trim() : state.name;
  // A new source with an export to upload is created disabled, pointing into
  // the uploads folder, and enabled only once the upload has arrived: a
  // failed upload never leaves the nightly ingest a source without its file.
  const waitForUpload = Boolean(file) && state.mode === "add";
  if (waitForUpload) settings.path = uploadFolder + "/" + name;
  try {
    if (state.mode === "add") await postJSON("/api/sources", { name, type: state.type, settings, enabled: !waitForUpload });
    else await postJSON("/api/sources/" + name, { settings });
    state.mode = "edit";
    state.name = name;
    for (const [field, value] of Object.entries(secrets)) await postJSON("/api/sources/" + name + "/secret", { field, value });
    if (file) await uploadExport(name, file);
    if (waitForUpload) await postJSON("/api/sources/" + name, { enabled: true });
    toast("Source " + name + " saved");
    sourceForm = null;
  } catch (error) {
    state.errors = error.fields || {};
    if (!Object.keys(state.errors).length) toast(error.message);
    state.values = Object.assign({}, state.values, settings);
  }
  refresh();
}

// Step 1 of Add: the types as cards.
function typeCards(types) {
  return card("Add a source", h("p", { class: "muted" }, "What do you want to add?"),
    h("div", { class: "type-cards" }, types.map((t) => h("button", { class: "type-card", onclick: () => { sourceForm = { mode: "add", type: t.type, values: {}, errors: {} }; refresh(); } },
      h("b", {}, t.label), h("span", { class: "muted" }, t.help)))),
    h("button", { onclick: () => { sourceForm = null; refresh(); } }, "Cancel"));
}

// Step 2: the form of one type.
async function sourceFormCard(state) {
  const info = typeInfo(state.type);
  if (state.type === "gdrive" && state.remotes === undefined) {
    const remotes = await getJSON("/api/rclone-remotes");
    state.remotes = remotes.remotes;
    state.remotesInstalled = remotes.installed;
  }
  const nameInput = h("input", { value: state.name || "", placeholder: "e.g. notes", maxlength: "40", pattern: "[a-z0-9_-]+" });
  const widgets = {};
  const fields = info.fields.map((field) => {
    const value = state.values[field.name] !== undefined ? state.values[field.name] : state.mode === "add" ? field.default : undefined;
    const widget = fieldWidget(field, value, state);
    widgets[field.name] = widget;
    return widget.node;
  });
  const title = (state.mode === "add" ? "New " : "Edit ") + info.label + (state.name ? ": " + state.name : "");
  const nameField = state.mode === "add" ? h("div", { class: "field" }, h("label", {}, "Name *"), nameInput,
    h("div", { class: "muted small" }, "1 to 40 characters: a-z, 0-9, - and _. It cannot be changed later."),
    state.errors.name ? h("div", { class: "err small" }, state.errors.name) : null) : null;
  const buttons = h("div", { class: "actions" },
    h("button", { class: "primary", onclick: () => saveSource(state, widgets, nameInput) }, "Save"),
    state.mode === "edit" && state.type === "notion" ? h("button", { onclick: async () => {
      try { const result = await postJSON("/api/sources/" + state.name + "/test", {}); toast((result.ok ? "✓ " : "✗ ") + result.message); } catch (error) { toast(error.message); }
    } }, "Test connection") : null,
    h("button", { onclick: () => { sourceForm = null; refresh(); } }, "Cancel"));
  return card(title, h("p", { class: "muted" }, info.help), nameField, fields, buttons);
}

function removeDialog(name, s) {
  const typed = h("input", { placeholder: name, autocomplete: "off", class: "full" });
  const purge = h("input", { type: "checkbox" });
  confirmAction("Remove source " + name, [
    h("p", {}, "The source stops being ingested. Its settings and saved secret are deleted."),
    h("label", { class: "check" }, purge, " Also delete its " + number(s.documents) + " documents from the index"),
    h("p", { class: "muted" }, "Without the box ticked, its documents stay searchable. Deleting them runs as a job and can't be undone except by restoring a backup."),
    h("label", {}, "Type " + name + " to confirm", typed)],
  () => runAction("Remove " + name, "/api/sources/" + name + "/remove", { confirm: typed.value.trim(), purge: purge.checked }, refresh));
}

function sourceRows(sources, overview) {
  const names = Object.keys(sources).sort();
  if (!names.length) return h("p", { class: "muted" }, "No sources yet. Add one to start.");
  return table(["Source", "Last run", "#Docs", "#Chunks", ""], names.map((name) => {
    const s = sources[name];
    const run = s.last_run || {};
    const removed = s.type === "removed";
    // A run of one source is a `kos ingest NAME` process: it needs no unit,
    // only that no job holding the ingest lock is running.
    const busy = lockBusy(overview);
    return h("tr", {},
      h("td", {}, dot(s.state), h("b", {}, name), " ", h("span", { class: "muted" }, removed ? "removed (documents kept)" : typeInfo(s.type).label),
        s.enabled === false ? [" ", pill("disabled", "warn")] : null, run.error ? h("div", { class: "mono err" }, run.error) : null),
      h("td", { class: "nowrap" }, s.state, " ", run.started_at ? ago(run.started_at) : ""),
      h("td", { class: "num" }, number(s.documents)), h("td", { class: "num" }, number(s.chunks)),
      h("td", {}, removed ? null : h("div", { class: "actions" },
        h("button", { disabled: Boolean(busy) || s.enabled === false, title: busy || "Ingest this source now",
          onclick: () => runAction("Run " + name, "/api/jobs/ingest", { sources: [name] }, refresh) }, "Run now"),
        h("button", { onclick: () => { sourceForm = { mode: "edit", type: s.type, name, values: Object.assign({}, s.settings), errors: {} }; refresh(); } }, "Edit"),
        h("button", { onclick: () => runAction((s.enabled === false ? "Enable " : "Disable ") + name, "/api/sources/" + name, { enabled: s.enabled === false }, refresh) },
          s.enabled === false ? "Enable" : "Disable"),
        h("button", { class: "danger", onclick: () => removeDialog(name, s) }, "Remove"))));
  }));
}

async function sourcesPage() {
  const types = await loadTypes();
  if (sourceForm && !sourceForm.type) return [typeCards(types)];
  if (sourceForm) return [await sourceFormCard(sourceForm)];
  const overview = await getJSON("/api/overview");
  const add = h("button", { class: "primary", onclick: () => { sourceForm = {}; refresh(); } }, "+ Add source");
  return [h("div", { class: "card" }, h("h2", {}, "Sources", add), sourceRows(overview.sources, overview)),
    await remoteFoldersCard(overview.sources),
    card("Timers", unitsTable(overview.units))];
}
