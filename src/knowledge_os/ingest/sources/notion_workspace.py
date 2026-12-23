"""What a Notion integration can see: discovery of pages and databases, the
areas chosen for a source, and the check of pages that seem to be gone."""

from . import notion_api as api
from .notion_api import NotionError, NotionRefused
from .notion_text import page_id, page_title, plain
from .skipped import SKIPPED_FOLDERS


# Ids of the pages listed in a setting; a wrong entry is an error, because
# ignoring it would index too much or too little.
def selected_ids(source, setting):
    ids = {}
    for address in source.get(setting) or []:
        digits = page_id(address)
        if digits is None:
            raise NotionError(f"{setting}: {address!r} is not the address or id of a Notion page or database")
        ids[digits] = address
    return ids


# (id, parent) of every id a parent object names. A row's parent names both
# its data source and the database holding it.
def parent_ids(parent):
    ids = []
    for key in ("data_source_id", "database_id", "page_id", "block_id"):
        digits = page_id(parent.get(key) or "")
        if digits:
            ids.append((key, digits))
    return ids


class Workspace:
    """What one scan learned: pages, databases, and where each thing lives."""

    def __init__(self, token, source):
        self.token = token
        self.include = selected_ids(source, "include_pages")
        self.exclude = selected_ids(source, "exclude_pages")
        self.archived = bool(source.get("include_archived"))
        self.pages = {}
        self.databases = {}
        self.parents = {}

    # Remember a page. Search lags behind edits, so of two copies of a page
    # the most recently edited one is kept.
    def add_page(self, page):
        digits = page_id(page["id"])
        known = self.pages.get(digits)
        if known is None or (page.get("last_edited_time") or "") > (known.get("last_edited_time") or ""):
            self.pages[digits] = page
            self.parents[digits] = page.get("parent") or {}

    # Remember a data source (the table of a database) and its database.
    def add_data_source(self, data_source):
        digits = page_id(data_source["id"])
        parent = data_source.get("parent") or {}
        self.databases[digits] = plain(data_source.get("title"))
        self.parents[digits] = parent
        database = page_id(parent.get("database_id") or "")
        if database and data_source.get("database_parent"):
            self.parents[database] = data_source["database_parent"]

    # Parent object of an id, asking Notion only when the listing did not say.
    # {} when Notion does not show it: the page itself is shared, not what is
    # above it.
    def parent_of(self, key, digits):
        if digits not in self.parents:
            path = {"page_id": "pages", "block_id": "blocks", "database_id": "databases",
                    "data_source_id": "data_sources"}[key]
            try:
                self.parents[digits] = api.call(self.token, "GET", f"/{path}/{digits}").get("parent") or {}
            except NotionRefused:
                self.parents[digits] = {}
        return self.parents[digits]

    # Whether a page is, or lies under, a page named like a technical folder
    # ("@eaDir"): importing a folder into Notion turns its sub-folders into
    # pages. Only parents already listed are followed, so this costs no request.
    def in_skipped_folder(self, digits):
        seen = set()
        pending = [digits]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            page = self.pages.get(current)
            name = page_title(page) if page else self.databases.get(current)
            if name in SKIPPED_FOLDERS:
                return True
            for _, above in parent_ids(self.parents.get(current) or {}):
                pending.append(above)
        return False

    # Whether a page belongs to the areas chosen for this source.
    def is_selected(self, page):
        if page.get("in_trash") or page.get("archived"):
            return False
        if page.get("is_archived") and not self.archived:
            return False
        if self.in_skipped_folder(page_id(page["id"])):
            return False
        if not self.include and not self.exclude:
            return True
        above = {page_id(page["id"])}
        pending = parent_ids(page.get("parent") or {})
        while pending:
            key, digits = pending.pop()
            if digits not in above:
                above.add(digits)
                pending.extend(parent_ids(self.parent_of(key, digits)))
        if above & set(self.exclude):
            return False
        return not self.include or bool(above & set(self.include))

    # Addresses of `include_pages` the integration cannot see (not shared with
    # it, or in the trash).
    def unshared(self):
        result = []
        for digits, address in self.include.items():
            if digits in self.parents:
                continue
            if not self._exists("pages", digits) and not self._exists("databases", digits):
                result.append(address)
        return result

    # Whether Notion shows an object to this integration.
    def _exists(self, path, digits):
        try:
            found = api.call(self.token, "GET", f"/{path}/{digits}")
        except NotionRefused:
            return False
        return not found.get("in_trash")


# List what the integration sees. Returns problem entries for the parts that
# could not be listed.
def discover(workspace):
    token = workspace.token
    problems = []
    data_sources = {}
    for page in api.listing(token, "/search", {"filter": {"property": "object", "value": "page"}}):
        if page.get("object") == "page":
            workspace.add_page(page)
    for found in api.listing(token, "/search", {"filter": {"property": "object", "value": "data_source"}}):
        if found.get("object") == "data_source" and not found.get("in_trash"):
            data_sources[found["id"]] = found
            workspace.add_data_source(found)
    body = {"result_type": "page", "archive_status": "all" if workspace.archived else "active"}
    for identifier, found in data_sources.items():
        try:
            for page in api.listing(token, f"/data_sources/{identifier}/query", body):
                if page.get("object") == "page":
                    workspace.add_page(page)
        except NotionRefused as error:
            problems.append({"uri": found.get("url") or f"notion:{identifier}",
                             "problem": f"cannot list every row of this database: {error}"})
    return problems


# Look up the indexed pages the listing lacks. Returns problem entries for
# those whose state is unknown; the ones that still exist join the workspace,
# and the others are left out, so the ingest deletes their documents.
# Raises when not one indexed page is visible any more: a wrong token or an
# integration removed from the workspace looks exactly like that.
def look_up_missing(workspace, indexed, allow_mass_delete):
    problems = []
    visible = not indexed
    for digits, uri in indexed.items():
        if digits in workspace.pages:
            visible = True
            continue
        try:
            workspace.add_page(api.call(workspace.token, "GET", f"/pages/{digits}"))
            visible = True
        except NotionRefused as error:
            if error.status != 404:
                problems.append({"uri": uri, "problem": str(error)})
    if not visible and not allow_mass_delete:
        raise NotionError(
            "none of the indexed pages is visible to this integration any more; check that the token belongs to the "
            "right workspace and that the pages are still shared with it, or re-run with --allow-mass-delete")
    return problems
