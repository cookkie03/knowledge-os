// Folders of the computer this browser runs on (ADR 17). The page reads the
// folder and sends what changed; the server only ever receives. In browsers
// with the File System Access API the chosen folder is remembered (a handle in
// IndexedDB, never a path) and synced again on request or every
// AUTO_MINUTES while the page is open. Elsewhere the folder is chosen again
// each time. Nothing takes effect before the final commit, so a sync can stop
// anywhere.
"use strict";

const AUTO_MINUTES = 15;
const RETRY_MINUTES = 5;
const PARALLEL_UPLOADS = 4;
const SYNC_ATTEMPTS = 3;
const canRemember = () => window.isSecureContext && "showDirectoryPicker" in window;

// What each source's card shows: {text, level, running, ask}. `ask` offers a
// button when the owner's click is needed: "permission" or "deletion".
const folderStatus = {};

// ---------------------------------------------------------- remembered folders

// Open the browser's database: one record per source, {source, handle, auto,
// syncedAt, hashes}. `hashes` avoids reading unchanged files again.
function folderDb() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open("kos-folders", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("folders", { keyPath: "source" });
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

// Run one operation of the store ("get", "getAll", "put" or "delete").
async function folderStore(operation, value) {
  const db = await folderDb();
  try {
    return await new Promise((resolve, reject) => {
      const store = db.transaction("folders", operation.startsWith("get") ? "readonly" : "readwrite").objectStore("folders");
      const request = value === undefined ? store[operation]() : store[operation](value);
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
  } finally {
    db.close();
  }
}

// Change some keys of a record, creating it when missing.
async function rememberFolder(source, changes) {
  const record = (await folderStore("get", source)) || { source, handle: null, auto: false, syncedAt: 0, hashes: {} };
  await folderStore("put", Object.assign(record, changes));
}

// ------------------------------------------------------------ reading a folder

const extensionOf = (path) => {
  const name = path.split("/").pop();
  return name.lastIndexOf(".") > 0 ? name.slice(name.lastIndexOf(".")).toLowerCase() : "";
};

// Collect the files of a directory handle as {path, open}. Hidden entries
// are skipped. In an application's data folder only its database is touched.
// An unreadable sub-folder throws: a partial listing would look like deletions.
async function filesOfHandle(root, rules) {
  const app = [];
  for (const name of rules.app_files) {
    try {
      const handle = await root.getFileHandle(name);
      app.push({ path: name, open: () => handle.getFile() });
    } catch (error) {
      if (error.name !== "NotFoundError" && error.name !== "TypeMismatchError") throw error;
    }
  }
  if (app.some((item) => item.path === rules.app_files[0])) return app;
  const found = [];
  const walk = async (folder, prefix) => {
    for await (const [name, handle] of folder.entries()) {
      if (name.startsWith(".")) continue;
      if (handle.kind === "directory") {
        if (!rules.skip_folders.includes(name)) await walk(handle, prefix + name + "/");
      } else if (rules.extensions.includes(extensionOf(name))) {
        found.push({ path: prefix + name, open: () => handle.getFile() });
        if (found.length > rules.max_files) throw new Error("more than " + number(rules.max_files) + " files; choose a smaller folder");
      }
    }
  };
  await walk(root, "");
  return found;
}

// The same from an <input webkitdirectory>, whose files are named
// "<folder>/<path>".
function filesOfInput(list, rules) {
  const all = Array.from(list).map((file) => ({ path: file.webkitRelativePath.split("/").slice(1).join("/"), open: async () => file }));
  if (all.some((item) => item.path === rules.app_files[0])) return all.filter((item) => rules.app_files.includes(item.path));
  return all.filter((item) => rules.extensions.includes(extensionOf(item.path)) &&
    !item.path.split("/").some((part) => part.startsWith(".") || rules.skip_folders.includes(part)));
}

async function sha256(file) {
  const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return Array.from(new Uint8Array(digest)).map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

// Describe every file for the server: path, size, date and hash. A file that
// cannot be read is listed as a problem, which keeps its document.
async function describeFiles(items, rules, hashes, onProgress) {
  const listed = [];
  const known = {};
  for (const item of items) {
    onProgress(listed.length, items.length);
    const limit = rules.app_files.includes(item.path) ? rules.max_app_bytes : rules.max_bytes;
    try {
      const file = await item.open();
      const entry = { path: item.path, size: file.size, mtime: file.lastModified };
      const cached = hashes[item.path];
      if (cached && cached.size === entry.size && cached.mtime === entry.mtime) entry.sha256 = cached.sha256;
      else if (file.size > 0 && file.size <= limit) entry.sha256 = await sha256(file);
      if (entry.sha256) known[item.path] = { size: entry.size, mtime: entry.mtime, sha256: entry.sha256 };
      listed.push(entry);
    } catch (error) {
      if (error.name === "NotAllowedError") throw error;
      listed.push({ path: item.path, size: 0, problem: error.name || "unreadable" });
    }
  }
  return { listed, known };
}

// --------------------------------------------------------------------- sending

const folderUrl = (source, step) => "/api/sources/" + encodeURIComponent(source) + "/folder" + (step ? "/" + step : "");

// Send one content. Throws Error with .status on refusal.
async function putContent(source, name, file) {
  let response;
  try {
    response = await fetch(folderUrl(source, "files/" + name), { method: "PUT", body: file,
      headers: { "Content-Type": "application/octet-stream", "X-KOS-CSRF": CSRF } });
  } catch (error) {
    if (error.name === "NotReadableError") throw Object.assign(new Error("a file changed while it was being sent"), { status: 412 });
    throw new Error("the connection was lost or the sync was cancelled; the next sync continues from here");
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(body.error || "refused with " + response.status), { status: response.status });
}

// Like postJSON, with the HTTP status on the error.
async function postFolder(source, step, payload) {
  const response = await fetch(folderUrl(source, step), { method: "POST", body: JSON.stringify(payload),
    headers: { "Content-Type": "application/json", "X-KOS-CSRF": CSRF } });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(body.error || "refused with " + response.status), { status: response.status });
  return body;
}

// Send the missing contents, a few at a time.
async function sendContents(source, needed, items, listed, onProgress) {
  const byName = {};
  listed.forEach((entry, index) => { if (entry.sha256) byName[entry.sha256 + extensionOf(entry.path)] = items[index]; });
  const queue = needed.slice();
  let done = 0;
  const worker = async () => {
    while (queue.length) {
      const name = queue.shift();
      if (!byName[name]) throw new Error("the server asked for a file that is not in this folder");
      try {
        await putContent(source, name, await byName[name].open());
      } catch (error) {
        queue.length = 0;
        throw error;
      }
      done += 1;
      onProgress(done, needed.length);
    }
  };
  await Promise.all(Array.from({ length: Math.min(PARALLEL_UPLOADS, needed.length) }, worker));
}

// Ask with the page's dialog; resolves to true or false.
function askConfirm(title, body) {
  return new Promise((resolve) => {
    confirmAction(title, body, () => resolve(true));
    const dialog = document.getElementById("confirm");
    dialog.addEventListener("close", () => { if (dialog.returnValue !== "ok") resolve(false); }, { once: true });
  });
}

const planSummary = (plan) => number(plan.added) + " new, " + number(plan.changed) + " changed, " + number(plan.removed) + " removed, " +
  number(plan.unchanged) + " unchanged" + (plan.problems ? ", " + number(plan.problems) + " unreadable or too large" : "");

// One attempt: list, compare, send, commit. Returns the final status text, or
// throws; an error with status 412 means the folder changed meanwhile.
async function syncOnce(source, folder, collect, options) {
  const rules = await getJSON(folderUrl(source));
  const record = (await folderStore("get", source)) || { hashes: {} };
  setFolder(source, { text: "Looking at the folder…", running: true });
  const items = await collect(rules);
  const { listed, known } = await describeFiles(items, rules, record.hashes || {}, (done, total) => {
    if (done % 20 === 0) setFolder(source, { text: "Reading files: " + number(done) + " / " + number(total), running: true });
  });
  await rememberFolder(source, { hashes: known });
  const listing = { folder, files: listed };
  const plan = await postFolder(source, "plan", listing);
  if (plan.same) return "Up to date, nothing to send";
  if (plan.mass_delete && !options.interactive) {
    setFolder(source, { text: "Waiting for you: " + number(plan.removed) + " files are gone from the folder.", level: "warn", ask: "deletion" });
    return null;
  }
  if ((options.confirm || plan.mass_delete) && !options.agreed) {
    setFolder(source, { text: "Waiting for your answer", level: "warn" });
    const agreed = await askConfirm("Send " + folder + " to " + source, [
      h("p", {}, planSummary(plan) + "; " + number(plan.needed.length) + " to send."),
      plan.openwhispr ? h("p", {}, "This is OpenWhispr's data folder: only its transcription database is sent. Dictations and notes are taken out of it, then the copy is deleted.") : null,
      plan.mass_delete ? h("p", { class: "err" }, "Most of what was indexed is no longer in this folder. Its documents will be removed from the index.") : null].filter(Boolean));
    if (!agreed) {
      setFolder(source, { text: "Not sent", level: "warn" });
      return null;
    }
    // A retry of the same sync does not ask again.
    options.agreed = true;
  }
  await postFolder(source, "start", { total: plan.needed.length });
  try {
    await sendContents(source, plan.needed, items, listed, (done, total) =>
      setFolder(source, { text: "Sending files: " + number(done) + " / " + number(total), running: true }));
    const result = await postFolder(source, "commit", Object.assign({ confirm_mass_delete: plan.mass_delete }, listing));
    return planSummary(result) + (result.indexing ? ". Indexing started, see Jobs" : ". Another job is running: it is indexed at the next ingest");
  } catch (error) {
    await postFolder(source, "stop", { error: error.message }).catch(() => {});
    throw error;
  }
}

// Sync one source from `collect(rules)`, one page at a time (a lock shared by
// the tabs of this browser). Returns true when it completed.
async function syncFolder(source, folder, collect, options) {
  return navigator.locks.request("kos-folder-" + source, { ifAvailable: true }, async (lock) => {
    if (!lock) { setFolder(source, { text: "Another tab of this browser is syncing it", level: "warn" }); return false; }
    for (let attempt = 1; ; attempt += 1) {
      try {
        const text = await syncOnce(source, folder, collect, options);
        if (text === null) return false;
        setFolder(source, { text, level: "ok" });
        await rememberFolder(source, { syncedAt: Date.now() });
        return true;
      } catch (error) {
        if (error.status === 412 && attempt < SYNC_ATTEMPTS) continue;
        if (error.name === "NotAllowedError") setFolder(source, { text: "The browser needs your permission to read the folder again.", level: "warn", ask: "permission" });
        else setFolder(source, { text: error.message, level: "bad" });
        return false;
      }
    }
  });
}

// Sync a remembered folder. The permission prompt needs a click, so only an
// interactive sync may show it.
async function syncRemembered(source, options) {
  const record = await folderStore("get", source);
  if (!record || !record.handle) return;
  let state = await record.handle.queryPermission({ mode: "read" });
  if (state !== "granted" && options.interactive) {
    setFolder(source, { text: "Answer the browser's question. “Allow on every visit” lets later syncs run without asking.", level: "warn" });
    state = await record.handle.requestPermission({ mode: "read" });
  }
  if (state !== "granted") {
    setFolder(source, { text: "The browser needs your permission to read the folder again.", level: "warn", ask: "permission" });
    return;
  }
  await syncFolder(source, record.handle.name, (rules) => filesOfHandle(record.handle, rules), options);
}

// Remember a newly chosen folder once its first sync succeeded.
async function adoptHandle(source, handle) {
  const options = { interactive: true, confirm: true };
  const done = await syncFolder(source, handle.name, (rules) => filesOfHandle(handle, rules), options);
  // A failed first sync is remembered too, so "Sync now" can continue it.
  if (done || folderStatus[source].level === "bad") await rememberFolder(source, { handle });
  refresh();
}

// Every minute: sync the remembered folders that are due.
async function autoSync() {
  if (!canRemember()) return;
  for (const record of await folderStore("getAll")) {
    const status = folderStatus[record.source] || {};
    const due = Date.now() - record.syncedAt >= AUTO_MINUTES * 60000;
    // After an error wait a few minutes instead of trying every minute.
    const resting = status.level === "bad" && Date.now() - status.at < RETRY_MINUTES * 60000;
    if (record.handle && record.auto && due && !resting && !status.running && !status.ask) await syncRemembered(record.source, {});
  }
}

// --------------------------------------------------------------------- display

function setFolder(source, status) {
  folderStatus[source] = Object.assign({ at: Date.now() }, status);
  const box = document.getElementById("folder-" + source);
  if (box) box.replaceChildren(...folderLine(source));
}

function folderLine(source) {
  const status = folderStatus[source];
  if (!status) return [];
  const line = [dot(status.running ? "running" : status.level || ""), status.text];
  if (status.ask) line.push(" ", h("button", { onclick: () => syncRemembered(source, { interactive: true }) }, status.ask === "deletion" ? "Review" : "Allow and sync"));
  return line;
}

async function chooseFolder(source) {
  let handle;
  try {
    handle = await window.showDirectoryPicker({ id: "kos-folder", mode: "read" });
  } catch (error) {
    if (error.name !== "AbortError") { toast(error.message); return; }
    setFolder(source, { text: "No folder chosen. The browser refuses to remember system folders such as ~/Library: use “Send once” for those.", level: "warn" });
    return;
  }
  await adoptHandle(source, handle);
}

// Accept a folder dropped on a source's box. The handle must be asked for
// before the first await, while the drop event still holds its data.
async function dropFolder(source, event) {
  event.preventDefault();
  const item = event.dataTransfer.items[0];
  if (!canRemember() || !item || !item.getAsFileSystemHandle) { toast("This browser cannot take a dropped folder: use “Send once”"); return; }
  const pending = item.getAsFileSystemHandle();
  try {
    const handle = await pending;
    if (!handle || handle.kind !== "directory") { toast("Drop one folder"); return; }
    await adoptHandle(source, handle);
  } catch (error) {
    setFolder(source, { text: error.name === "AbortError"
      ? "The browser does not let a page remember this folder. For system folders such as ~/Library use “Send once”."
      : "The browser could not open this folder: " + error.message, level: "warn" });
  }
}

function folderBox(source, settings, record) {
  const remembered = record && record.handle;
  const busy = Boolean((folderStatus[source] || {}).running);
  const input = h("input", { type: "file", webkitdirectory: true, class: "hidden", "aria-label": "Folder to send once to " + source });
  input.addEventListener("change", () => {
    if (!input.files.length) return;
    const folder = input.files[0].webkitRelativePath.split("/")[0];
    syncFolder(source, folder, async (rules) => filesOfInput(input.files, rules), { interactive: true, confirm: true });
  });
  const auto = h("input", { type: "checkbox", checked: Boolean(record && record.auto), onchange: async () => { await rememberFolder(source, { auto: auto.checked }); autoSync(); } });
  return h("div", { class: "folder-box", ondragover: (event) => event.preventDefault(), ondrop: (event) => dropFolder(source, event) },
    h("div", {}, h("b", {}, source), " ", h("span", { class: "muted" }, settings.computer + (settings.folder ? ": " + settings.folder : "")),
      remembered ? [" ", pill("remembered here: " + record.handle.name, "ok"), record.syncedAt ? [" last sync ", ago(new Date(record.syncedAt).toISOString())] : null] : null),
    h("div", { class: "actions" },
      remembered ? h("button", { class: "primary", disabled: busy, onclick: () => syncRemembered(source, { interactive: true }) }, "Sync now") : null,
      canRemember() ? h("button", { class: remembered ? "" : "primary", disabled: busy, onclick: () => chooseFolder(source) }, remembered ? "Change folder…" : "Choose folder…") : null,
      h("button", { disabled: busy, title: "Pick the folder for this time only", onclick: () => input.click() }, "Send once…"), input,
      remembered ? h("label", { class: "check" }, auto, " Sync every " + AUTO_MINUTES + " minutes while this page is open") : null,
      remembered ? h("button", { disabled: busy, onclick: async () => { await rememberFolder(source, { handle: null, auto: false }); delete folderStatus[source]; refresh(); } }, "Forget here") : null),
    h("div", { id: "folder-" + source, class: "small", role: "status" }, folderLine(source)));
}

// The card of the Sources section, or null without such a source.
async function remoteFoldersCard(sources) {
  const names = Object.keys(sources).filter((name) => sources[name].type === "remote-folder").sort();
  if (!names.length) return h("div", {});
  if (!window.isSecureContext) {
    return card("Folders from this computer", h("p", { class: "warn-text" }, "The browser lets a page read folders only over HTTPS or on localhost. Open the dashboard at its https:// address."));
  }
  const records = {};
  for (const record of await folderStore("getAll")) {
    if (names.includes(record.source)) records[record.source] = record;
    else await folderStore("delete", record.source); // the source was removed
  }
  return card("Folders from this computer",
    h("p", { class: "muted" }, canRemember()
      ? "Drop a folder on its box or choose it. This browser reads it and sends only what changed, so a sync runs only while this page is open. Knowledge OS learns the folder's name, never its full path."
      : "This browser cannot remember a folder (Chrome and Edge can). Choose it again with “Send once” to update it: only what changed is sent, while this page is open."),
    names.map((name) => folderBox(name, sources[name].settings, records[name])));
}

// Tell the server at once when the page closes in the middle of a sync.
window.addEventListener("pagehide", () => {
  for (const [source, status] of Object.entries(folderStatus)) {
    if (status.running) {
      fetch(folderUrl(source, "stop"), { method: "POST", keepalive: true, body: JSON.stringify({ error: "the page was closed; the next sync continues from here" }),
        headers: { "Content-Type": "application/json", "X-KOS-CSRF": CSRF } });
    }
  }
});

setInterval(autoSync, 60000);
setTimeout(autoSync, 2000);
