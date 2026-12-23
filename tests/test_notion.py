"""The Notion source end to end, against a simulated API.

FakeNotion answers at the HTTP level with synthetic pages, so the tests cover
the requests, the retries and the whole ingest. No network, no real token."""

import datetime
import email.message
import io
import json
import re
import types
import urllib.error
import urllib.parse

import pytest

from knowledge_os import search
from knowledge_os.ingest import pipeline
from knowledge_os.ingest.sources import notion, notion_api
from knowledge_os.ingest.sources.notion_text import page_id, strip_signatures
from knowledge_os.store import documents, links

EDITED = "2026-01-01T10:00:00.000Z"
LATER = "2026-01-02T10:00:00.000Z"


# A readable, valid page id: uid(7) -> "00000000-0000-4000-8000-000000000007".
def uid(number):
    return f"00000000-0000-4000-8000-{number:012d}"


class Reply:
    """What urlopen returns: a body usable in a `with` block."""

    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class Space:
    """One simulated workspace, reached with its own token."""

    def __init__(self, name):
        self.name = name
        self.pages = {}
        self.markdown = {}
        self.data_sources = {}
        self.databases = {}
        self.blocks = {}
        self.properties = {}
        self.unlisted = set()  # visible, but missing from /search

    # Add a page (or, with `row_of`, a row of that data source).
    def page(self, number, title, body="", parent=None, row_of=None, properties=None, **extra):
        if row_of is not None:
            source = self.data_sources[uid(row_of)]
            parent = {"type": "data_source_id", "data_source_id": uid(row_of),
                      "database_id": source["parent"]["database_id"]}
        values = {"Name": {"id": "title", "type": "title", "title": [{"plain_text": title}]}}
        values.update(properties or {})
        self.pages[uid(number)] = dict({
            "object": "page", "id": uid(number), "in_trash": False, "is_archived": False,
            "url": f"https://app.notion.com/p/{title.replace(' ', '-')}-{uid(number).replace('-', '')}",
            "created_time": EDITED, "last_edited_time": EDITED,
            "parent": parent or {"type": "workspace", "workspace": True}, "properties": values}, **extra)
        self.markdown[uid(number)] = {"markdown": body, "truncated": False, "unknown_block_ids": []}
        return self.pages[uid(number)]

    # Add a database with one data source.
    def database(self, number, source_number, title, parent):
        self.databases[uid(number)] = {"object": "database", "id": uid(number), "parent": parent}
        self.data_sources[uid(source_number)] = {
            "object": "data_source", "id": uid(source_number), "title": [{"plain_text": title}],
            "url": f"https://app.notion.com/p/{uid(number).replace('-', '')}",
            "parent": {"type": "database_id", "database_id": uid(number)}, "database_parent": parent}

    def edit(self, number, body, when=LATER):
        self.markdown[uid(number)]["markdown"] = body
        self.pages[uid(number)]["last_edited_time"] = when


class FakeNotion:
    """The API: routes requests to the workspace the token belongs to."""

    def __init__(self):
        self.spaces = {}
        self.requests = []
        self.failures = []  # (path pattern, [error or exception, ...]) used up in order
        self.page_size = 2

    def error(self, status, code, headers=None, message="synthetic failure", **extra):
        fields = email.message.Message()
        for name, value in (headers or {}).items():
            fields[name] = value
        body = json.dumps(dict({"code": code, "message": message}, **extra)).encode()
        return urllib.error.HTTPError("u", status, code, fields, io.BytesIO(body))

    # Make requests whose path matches fail; `times` None means always.
    def fail(self, pattern, make, times=None):
        self.failures.append([pattern, make, times])

    def urlopen(self, request, timeout):
        path = request.full_url.removeprefix(notion_api.API)
        self.requests.append((request.get_method(), path))
        for failure in self.failures:
            if re.search(failure[0], path) and failure[2] != 0:
                if failure[2] is not None:
                    failure[2] -= 1
                raise failure[1]()
        assert request.get_header("Notion-version") == notion_api.VERSION
        space = self.spaces.get(request.get_header("Authorization").removeprefix("Bearer "))
        if space is None:
            raise self.error(401, "unauthorized", message="API token is invalid.")
        body = json.loads(request.data) if request.data else {}
        return Reply(json.dumps(self.answer(space, request.get_method(), path, body)).encode())

    def answer(self, space, method, path, body):
        address = urllib.parse.urlsplit(path)
        parts = address.path.strip("/").split("/")
        query = urllib.parse.parse_qs(address.query)
        if path == "/users/me":
            return {"object": "user", "name": "Test integration", "bot": {"workspace_name": space.name}}
        if parts[0] == "search":
            if body["filter"]["value"] == "page":
                found = [page for key, page in space.pages.items()
                         if key not in space.unlisted and not page["in_trash"]]
            else:
                found = list(space.data_sources.values())
            return self.paged(found, body)
        if parts[0] == "data_sources" and method == "POST":
            found = []
            for page in space.pages.values():
                archived = page["is_archived"] and body["archive_status"] != "all"
                if page["parent"].get("data_source_id") == self.key(parts[1]) and not archived and not page["in_trash"]:
                    found.append(page)
            return self.paged(found, body)
        if parts[0] == "pages" and parts[2:] == ["markdown"]:
            assert query["markdown_version"] == ["v2"]
            return self.one(space.markdown, parts[1])
        if parts[0] == "pages" and parts[2:3] == ["properties"]:
            return self.paged(space.properties[parts[3]], {"start_cursor": query.get("start_cursor", ["0"])[0]})
        return self.one(getattr(space, parts[0]), parts[1])

    def key(self, text):
        digits = page_id(text)
        return "-".join((digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:]))

    def one(self, objects, identifier):
        found = objects.get(self.key(identifier))
        if found is None:
            raise self.error(404, "object_not_found")
        return found

    def paged(self, found, body):
        start = int(body.get("start_cursor") or 0)
        end = start + self.page_size
        more = end < len(found)
        return {"results": found[start:end], "has_more": more, "next_cursor": str(end) if more else None}

    # Requests that read a page body, as page ids.
    def bodies_read(self):
        return [path.split("/")[2] for _, path in self.requests if "/markdown" in path]


class CountingEmbedder:
    """Counts the texts embedded, to prove an unchanged sync embeds nothing."""

    def __init__(self, inner):
        self.inner = inner
        self.model = inner.model
        self.dimensions = inner.dimensions
        self.count = 0

    def embed_documents(self, texts):
        self.count += len(texts)
        return self.inner.embed_documents(texts)


@pytest.fixture
def api(monkeypatch):
    fake = FakeNotion()
    fake.sleeps = []
    monkeypatch.setattr(notion_api.urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setattr(notion_api.time, "sleep", fake.sleeps.append)
    monkeypatch.setattr(notion_api, "_MIN_INTERVAL", 0)
    return fake


@pytest.fixture
def setup(api, make_runtime, tmp_path):
    """Factory: setup("name", ...) -> (runtime, [Space, ...]), one source,
    one token file and one workspace per name. Keyword `settings` is TOML
    added to every source."""

    def factory(*names, settings=""):
        tables = ""
        spaces = []
        for name in names:
            token_file = tmp_path / f"{name}.token"
            token_file.write_text(f"ntn_{name}\n")
            tables += f'[[sources]]\nname = "{name}"\ntype = "notion"\ntoken_file = "{token_file}"\n{settings}\n'
            spaces.append(Space(f"{name} space"))
            api.spaces[f"ntn_{name}"] = spaces[-1]
        return make_runtime(tables), spaces

    return factory


def ingest(rt, **kwargs):
    logs = []
    embedder = CountingEmbedder(rt["embedder"])
    results = pipeline.run(rt["db"], embedder, rt["config"], log=logs.append, **kwargs)
    return results, embedder.count, logs


def titles(rt, source):
    rows = rt["db"].execute("SELECT title FROM documents WHERE source = ? ORDER BY title", (source,))
    return [row["title"] for row in rows]


def document(rt, title):
    row = rt["db"].execute("SELECT id FROM documents WHERE title = ?", (title,)).fetchone()
    return documents.get_document(rt["db"], row["id"])


# ------------------------------------------------------- workspaces and areas


def test_two_workspaces_sync_as_independent_sources(api, setup):
    rt, (alpha, beta) = setup("alpha", "beta")
    alpha.page(1, "Greenhouse", "Water the ferns.")
    beta.page(2, "Workshop", "Oil the lathe.")
    beta.page(3, "Shared text", "Water the ferns.")
    results, _, _ = ingest(rt)
    assert (results["alpha"]["added"], results["beta"]["added"]) == (1, 2)
    assert titles(rt, "alpha") == ["Greenhouse"] and titles(rt, "beta") == ["Shared text", "Workshop"]

    # Revoking one token stops that source only, and removes nothing.
    del api.spaces["ntn_alpha"]
    beta.edit(2, "Oil the lathe weekly.")
    results, _, logs = ingest(rt)
    assert "refused the token" in results["alpha"]["error"]
    assert results["beta"]["updated"] == 1
    assert titles(rt, "alpha") == ["Greenhouse"]
    status = {row["source"]: row["status"] for row in rt["db"].execute("SELECT * FROM source_runs")}
    assert status == {"alpha": "failed", "beta": "ok"}
    assert "ntn_" not in "\n".join(logs)

    # A new token for the same workspace picks up where the old one stopped.
    api.spaces["ntn_rotated"] = alpha
    source = rt["config"]["sources"][0]
    with open(source["token_file"], "w") as file:
        file.write("ntn_rotated")
    results, embedded, _ = ingest(rt)
    assert results["alpha"]["unchanged"] == 1 and embedded == 0


def test_include_and_exclude_choose_areas_through_every_kind_of_parent(setup):
    area = "https://www.notion.so/acme/Area-" + uid(1).replace("-", "") + "?pvs=4"
    hidden = uid(5)
    rt, (space,) = setup("alpha", settings=f'include_pages = ["{area}"]\nexclude_pages = ["{hidden}"]')
    space.page(1, "Area", "Top.")
    space.page(2, "Under a toggle", "Nested.", parent={"type": "block_id", "block_id": uid(20)})
    space.blocks[uid(20)] = {"parent": {"type": "block_id", "block_id": uid(21)}}
    space.blocks[uid(21)] = {"parent": {"type": "page_id", "page_id": uid(1)}}
    space.database(30, 31, "Tasks", {"type": "page_id", "page_id": uid(2)})
    space.page(3, "Task row", "Row.", row_of=31)
    space.page(4, "Elsewhere", "Outside the area.")
    space.page(5, "Hidden", "Skipped.", parent={"type": "page_id", "page_id": uid(1)})
    space.page(6, "Under hidden", "Skipped too.", parent={"type": "page_id", "page_id": uid(5)})
    ingest(rt)
    assert titles(rt, "alpha") == ["Area", "Task row", "Under a toggle"]


def test_pages_named_like_technical_folders_are_left_out(setup):
    rt, (space,) = setup("alpha")
    space.page(1, "Photos", "Kept.")
    space.page(2, "Old folder", "Indexed first.", parent={"type": "page_id", "page_id": uid(1)})
    space.page(3, "thumbnail.jpg", "Noise.", parent={"type": "page_id", "page_id": uid(2)})
    space.database(30, 31, "Files", {"type": "page_id", "page_id": uid(2)})
    space.page(4, "Row", "Noise too.", row_of=31)
    ingest(rt)
    assert len(titles(rt, "alpha")) == 4
    space.pages[uid(2)]["properties"]["Name"]["title"][0]["plain_text"] = "@eaDir"
    rt["config"]["ingest"]["mass_delete_ratio"] = 1.0
    ingest(rt)
    assert titles(rt, "alpha") == ["Photos"]


def test_a_database_can_be_the_chosen_area(setup):
    rt, (space,) = setup("alpha", settings=f'include_pages = ["https://www.notion.so/{uid(30)}?v={uid(99)}"]')
    space.database(30, 31, "Tasks", {"type": "workspace", "workspace": True})
    space.page(1, "Row", "In.", row_of=31)
    space.page(2, "Other", "Out.")
    ingest(rt)
    assert titles(rt, "alpha") == ["Row"]


def test_an_area_that_is_not_shared_is_reported_and_deletes_nothing(setup):
    rt, (space,) = setup("alpha")
    space.page(1, "Area", "Top.")
    space.page(2, "Child", "Nested.", parent={"type": "page_id", "page_id": uid(1)})
    ingest(rt)
    rt["config"]["sources"][0]["include_pages"] = [uid(1), uid(2)]
    del space.pages[uid(1)]
    results, _, logs = ingest(rt)
    assert results["alpha"]["unreadable"] == 1 and results["alpha"]["deleted"] == 0
    assert any("not visible to this integration" in line for line in logs)
    assert titles(rt, "alpha") == ["Area", "Child"]


def test_connection_check_says_what_is_shared(setup):
    rt, (space,) = setup("alpha")
    source = rt["config"]["sources"][0]
    with pytest.raises(notion.NotionError, match="no page is shared"):
        notion.check(source)
    space.page(1, "Area", "Top.")
    assert notion.check(source) == "Test integration in workspace alpha space; it sees 1 pages and 0 databases"
    with pytest.raises(notion.NotionError, match=uid(9)):
        notion.check(dict(source, include_pages=[uid(1), uid(9)]))
    with pytest.raises(notion.NotionError, match="not the address or id"):
        notion.check(dict(source, exclude_pages=["Area"]))


# -------------------------------------------------------------------- content


# Explicit links (issue #39): relation values, read whole even when the page
# response cuts them short, and page links in the body, keyed by page id.
def test_relations_and_page_links_become_explicit_links(api, setup):
    rt, (space,) = setup("alpha")
    space.database(30, 31, "Tasks", {"type": "workspace", "workspace": True})
    space.page(1, "Greenhouse", f'See <page url="https://app.notion.com/p/{uid(2).replace("-", "")}">the heater</page>.')
    space.page(3, "Shed", "Tools.")
    space.properties["rel%3A"] = [{"type": "relation", "relation": {"id": uid(number)}} for number in (1, 3, 40)]
    space.page(2, "Fix the heater", "Before winter.", row_of=31, properties={
        "Project": {"id": "rel%3A", "type": "relation", "relation": [{"id": uid(1)}], "has_more": True}})
    ingest(rt)
    resolved = {}
    for row in links.resolved_links(rt["db"]):
        source = rt["db"].execute("SELECT title FROM documents WHERE id = ?", (row["document_id"],)).fetchone()
        target = None
        if row["target_id"] is not None:
            target = rt["db"].execute("SELECT title FROM documents WHERE id = ?", (row["target_id"],)).fetchone()["title"]
        resolved[(source["title"], row["target"])] = target
    digits = {number: uid(number).replace("-", "") for number in (1, 2, 3, 40)}
    assert resolved[("Fix the heater", digits[1])] == "Greenhouse"
    assert resolved[("Fix the heater", digits[3])] == "Shed"  # beyond the first page of values
    assert resolved[("Fix the heater", digits[40])] is None  # a page the integration cannot see
    assert resolved[("Greenhouse", digits[2])] == "Fix the heater"


def test_row_properties_relations_and_place_reach_the_search_results(api, setup):
    rt, (space,) = setup("alpha")
    space.database(30, 31, "Tasks", {"type": "workspace", "workspace": True})
    space.page(1, "Greenhouse", "Glass.")
    space.properties["rel%3A"] = [{"type": "relation", "relation": {"id": uid(number)}} for number in (1, 2, 40)]
    space.page(2, "Fix the heater", "Before winter.", row_of=31, properties={
        "Project": {"id": "rel%3A", "type": "relation", "relation": [{"id": uid(1)}], "has_more": True},
        "Status": {"id": "s", "type": "status", "status": {"name": "Open"}},
        "Total": {"id": "t", "type": "rollup", "rollup": {"type": "array", "array": [
            {"type": "number", "number": 3}, {"type": "date", "date": {"start": "2026-02-01"}}]}},
        "Late": {"id": "l", "type": "formula", "formula": {"type": "boolean", "boolean": False}},
        "Due": {"id": "d", "type": "formula", "formula": {"type": "date", "date": {"start": "2026-03-01"}}},
        "Ref": {"id": "u", "type": "unique_id", "unique_id": {"prefix": "JOB", "number": 7}},
        "Files": {"id": "f", "type": "files", "files": [
            {"name": "plan.pdf", "type": "file", "file": {"url": "https://files.example/x?X-Amz-Signature=1"}},
            {"name": "photo", "type": "external", "external": {"url": "https://example.com/photo"}}]},
    })
    ingest(rt)
    row = document(rt, "Fix the heater")
    unseen = "https://app.notion.com/p/" + uid(40).replace("-", "")
    assert row["text"].splitlines()[2:9] == [
        "Due: 2026-03-01", "Files: plan.pdf, photo (https://example.com/photo)", "Late: no",
        f"Project: Greenhouse, Fix the heater, {unseen}", "Ref: JOB-7", "Status: Open", "Total: 3, 2026-02-01"]
    assert row["kind"] == "database-row"
    assert row["meta"]["page_id"] == uid(2) and row["meta"]["database"] == "Tasks"
    assert row["meta"]["workspace"] == "alpha space" and "not_imported" not in row["meta"]
    hit = search.search(rt["db"], rt["embedder"], rt["config"], "Before winter.", mode="keyword")[0]
    assert hit["sources"][0]["location"] == "alpha space / Tasks"


def test_blocks_left_out_are_fetched_and_the_rest_is_reported(api, setup):
    rt, (space,) = setup("alpha")

    def tag(number, kind):
        return f'<unknown url="https://app.notion.com/p/x#{uid(number).replace("-", "")}" alt="{kind}"/>'

    space.page(1, "Long page", f"Start.\n\n{tag(50, 'toggle')}\n\nEnd.\n\n{tag(51, 'child_page')}\n\n{tag(52, 'link_preview')}")
    space.markdown[uid(1)].update(truncated=True, unknown_block_ids=[uid(50), uid(51)])
    space.markdown[uid(50)] = {"markdown": f"Middle.\n\n{tag(53, 'toggle')}", "truncated": True,
                               "unknown_block_ids": [uid(53)]}
    space.markdown[uid(53)] = {"markdown": "Deep.", "truncated": False, "unknown_block_ids": []}
    results, _, logs = ingest(rt)
    text = document(rt, "Long page")["text"]
    assert text.index("Start.") < text.index("Middle.") < text.index("Deep.") < text.index("End.")
    meta = document(rt, "Long page")["meta"]
    assert meta["truncated"] and meta["not_imported"] == {"child_page": 1, "link_preview": 1}
    assert results["alpha"]["incomplete"] == 1
    assert any("indexed without: 1 child_page, 1 link_preview" in line for line in logs)


def test_file_link_signatures_are_neither_stored_nor_embedded_again(setup):
    rt, (space,) = setup("alpha")
    link = "![Plan](https://files.example/w/plan.png?X-Amz-Date={0}&X-Amz-Signature=secret{0}) and [site](https://example.com/?q=1)"
    space.page(1, "Plan", link.format(1))
    ingest(rt)
    text = document(rt, "Plan")["text"]
    assert "![Plan](https://files.example/w/plan.png) and [site](https://example.com/?q=1)" in text
    space.edit(1, link.format(2))
    results, embedded, _ = ingest(rt)
    assert results["alpha"]["updated"] == 1 and embedded == 0
    assert strip_signatures("https://f.example/a?expirationTimestamp=1&signature=b c") == "https://f.example/a c"


def test_a_page_with_only_a_title_is_kept_and_a_blank_one_is_empty(setup):
    rt, (space,) = setup("alpha")
    space.page(1, "Just a title")
    space.page(2, "")
    results, _, _ = ingest(rt)
    assert results["alpha"]["added"] == 2 and results["alpha"]["empty"] == 1
    assert document(rt, "Just a title")["text"] == "# Just a title"


# ----------------------------------------------- incremental sync, deletions


def test_a_second_sync_without_changes_reads_and_embeds_nothing(api, setup):
    rt, (space,) = setup("alpha")
    space.database(30, 31, "Tasks", {"type": "workspace", "workspace": True})
    for number in range(1, 6):
        space.page(number, f"Page {number}", f"Text number {number}.")
    space.page(6, "Row", "Row text.", row_of=31)
    results, embedded, _ = ingest(rt)
    assert results["alpha"]["added"] == 6 and embedded > 0
    api.requests.clear()
    results, embedded, _ = ingest(rt)
    stats = results["alpha"]
    assert (stats["unchanged"], stats["added"], stats["updated"], stats["deleted"]) == (6, 0, 0, 0)
    assert embedded == 0 and api.bodies_read() == []

    space.edit(3, "Text number three, revised.")
    results, _, _ = ingest(rt)
    assert results["alpha"]["updated"] == 1 and api.bodies_read() == [uid(3)]


def test_a_renamed_page_keeps_its_document(setup):
    rt, (space,) = setup("alpha")
    space.page(1, "Old name", "Same text.")
    ingest(rt)
    before = document(rt, "Old name")
    # The address of an index built before Notion changed its link format.
    with rt["db"]:
        old = "https://www.notion.so/Old-name-" + uid(1).replace("-", "")
        rt["db"].execute("UPDATE documents SET uri = ?", (old,))
    results, _, _ = ingest(rt)
    assert results["alpha"]["unchanged"] == 1 and results["alpha"]["deleted"] == 0
    space.page(1, "New name", "Same text.", last_edited_time=LATER)
    results, _, _ = ingest(rt)
    assert results["alpha"]["updated"] == 1 and results["alpha"]["deleted"] == 0
    after = document(rt, "New name")
    assert (after["id"], after["uri"]) == (before["id"], old)
    assert "New-name" in after["meta"]["url"]


def test_a_page_edited_within_the_last_minutes_is_read_once_more(setup, monkeypatch):
    edited = datetime.datetime.fromisoformat(EDITED)

    # The adapter's clock, set to some minutes after the edit.
    def set_clock(minutes):
        class Clock(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return edited + datetime.timedelta(minutes=minutes)

        monkeypatch.setattr(notion.datetime, "datetime", Clock)

    rt, (space,) = setup("alpha")
    space.page(1, "Draft", "First words.")
    monkeypatch.setattr(notion, "datetime", types.SimpleNamespace(
        datetime=None, timedelta=datetime.timedelta, UTC=datetime.UTC))
    set_clock(1)
    ingest(rt)
    # A second edit in the same minute leaves the rounded time as it was.
    space.markdown[uid(1)]["markdown"] = "Last words."
    set_clock(60)
    results, _, _ = ingest(rt)
    assert results["alpha"]["updated"] == 1 and "Last words." in document(rt, "Draft")["text"]
    results, _, _ = ingest(rt)
    assert results["alpha"]["unchanged"] == 1


def test_deletions_follow_trash_archive_and_unsharing_but_not_search_gaps(setup):
    rt, (space,) = setup("alpha")
    space.database(30, 31, "Tasks", {"type": "workspace", "workspace": True})
    for number in range(1, 8):
        space.page(number, f"Page {number}", f"Text number {number}.")
    space.page(8, "Row", "Row text.", row_of=31)
    ingest(rt)
    space.pages[uid(1)]["in_trash"] = True
    del space.pages[uid(2)]
    space.pages[uid(8)]["is_archived"] = True
    space.unlisted.add(uid(3))
    results, _, _ = ingest(rt)
    assert results["alpha"]["deleted"] == 3 and results["alpha"]["unchanged"] == 5
    assert "Page 3" in titles(rt, "alpha") and "Row" not in titles(rt, "alpha")

    rt["config"]["sources"][0]["include_archived"] = True
    ingest(rt)
    assert "Row" in titles(rt, "alpha")


def test_rows_missing_from_search_are_found_in_their_database(setup):
    rt, (space,) = setup("alpha")
    space.database(30, 31, "Tasks", {"type": "workspace", "workspace": True})
    space.page(1, "Listed row", "One.", row_of=31)
    space.page(2, "Unlisted row", "Two.", row_of=31)
    space.unlisted.add(uid(2))
    results, _, _ = ingest(rt)
    assert results["alpha"]["added"] == 2


def test_a_workspace_that_shows_nothing_any_more_deletes_nothing(api, setup):
    # Fewer documents than the mass-deletion guard looks at.
    rt, (space,) = setup("alpha")
    space.page(1, "Greenhouse", "Water the ferns.")
    ingest(rt)
    api.spaces["ntn_alpha"] = Space("someone else's space")
    api.spaces["ntn_alpha"].page(9, "Unrelated", "Not ours.")
    results, _, _ = ingest(rt)
    assert "none of the indexed pages is visible" in results["alpha"]["error"]
    assert titles(rt, "alpha") == ["Greenhouse"]
    results, _, _ = ingest(rt, allow_mass_delete=True)
    assert results["alpha"]["deleted"] == 1


# ----------------------------------------------------------------- robustness


def test_an_outage_while_loading_stops_the_source_and_the_next_run_resumes(api, setup):
    rt, (space,) = setup("alpha")
    for number in range(1, 5):
        space.page(number, f"Page {number}", f"Text number {number}.")
    api.fail(f"{uid(3)}/markdown", lambda: TimeoutError("timed out"), times=6)
    results, _, _ = ingest(rt)
    assert "kept failing" in results["alpha"]["error"]
    assert titles(rt, "alpha") == ["Page 1", "Page 2"]
    assert uid(4) not in api.bodies_read()
    api.requests.clear()
    results, _, _ = ingest(rt)
    assert results["alpha"]["added"] == 2 and results["alpha"]["unchanged"] == 2
    assert api.bodies_read() == [uid(3), uid(4)]


def test_an_outage_while_scanning_deletes_nothing(api, setup):
    rt, (space,) = setup("alpha")
    for number in range(1, 6):
        space.page(number, f"Page {number}", f"Text number {number}.")
    ingest(rt)
    calls = []

    # The first page of the listing arrives, the second never does.
    def second_page_fails():
        calls.append(1)
        return api.error(503, "service_unavailable")

    original = api.paged

    def paged(found, body):
        if body.get("start_cursor"):
            raise second_page_fails()
        return original(found, body)

    api.paged = paged
    results, _, _ = ingest(rt)
    assert "error" in results["alpha"] and len(calls) == 6
    assert len(titles(rt, "alpha")) == 5


def test_one_refused_page_is_counted_and_its_document_kept(api, setup):
    rt, (space,) = setup("alpha")
    for number in range(1, 4):
        space.page(number, f"Page {number}", f"Text number {number}.")
    ingest(rt)
    space.edit(1, "Changed.")
    space.edit(2, "Changed too.")
    api.fail(f"{uid(1)}/markdown", lambda: api.error(403, "restricted_resource"))
    results, _, _ = ingest(rt)
    assert results["alpha"]["failed"] == 1 and results["alpha"]["updated"] == 1
    assert "Text number 1." in document(rt, "Page 1")["text"]


def test_a_lookup_that_is_refused_keeps_the_document(api, setup):
    rt, (space,) = setup("alpha")
    space.page(1, "Page 1", "One.")
    space.page(2, "Page 2", "Two.")
    ingest(rt)
    space.unlisted.add(uid(2))
    api.fail(f"^/pages/{uid(2).replace('-', '')}$", lambda: api.error(403, "restricted_resource"))
    results, _, _ = ingest(rt)
    assert results["alpha"]["unreadable"] == 1 and results["alpha"]["deleted"] == 0


def test_a_database_that_cannot_be_listed_whole_is_reported(api, setup):
    rt, (space,) = setup("alpha")
    space.database(30, 31, "Tasks", {"type": "workspace", "workspace": True})
    space.page(1, "Row", "One.", row_of=31)
    original = api.paged

    def paged(found, body):
        reply = original(found, body)
        if "archive_status" in body:
            reply["request_status"] = {"type": "incomplete", "incomplete_reason": "query_result_limit_reached"}
        return reply

    api.paged = paged
    results, _, logs = ingest(rt)
    assert results["alpha"]["added"] == 1 and results["alpha"]["unreadable"] == 1
    assert any("10,000" in line for line in logs)


def test_rate_limits_wait_as_told_and_give_up_on_long_ones(api, setup):
    rt, (space,) = setup("alpha")
    space.page(1, "Page", "Text.")
    api.fail("^/users/me", lambda: api.error(429, "rate_limited", {"Retry-After": "17"}), times=2)
    results, _, _ = ingest(rt)
    assert results["alpha"]["added"] == 1 and api.sleeps == [17, 17]
    api.fail("^/users/me", lambda: api.error(429, "rate_limited", {"Retry-After": "7200"}), times=1)
    results, _, _ = ingest(rt)
    assert "7200 seconds" in results["alpha"]["error"] and api.sleeps == [17, 17]
    blocked = {"rate_limit_reason": "public_api_request_blocked"}
    api.fail("^/users/me", lambda: api.error(429, "rate_limited", additional_data=blocked), times=1)
    results, _, _ = ingest(rt)
    assert "blocked" in results["alpha"]["error"] and api.sleeps == [17, 17]


@pytest.mark.parametrize("cursor", [None, "same"])
def test_broken_paging_is_an_error_not_an_endless_or_short_listing(monkeypatch, cursor):
    replies = []

    def call(token, method, path, body=None):
        replies.append(1)
        assert len(replies) < 5, "keeps paging"
        return {"results": [], "has_more": True, "next_cursor": cursor}

    monkeypatch.setattr(notion_api, "call", call)
    with pytest.raises(notion.NotionError, match="cursor"):
        list(notion_api.listing("t", "/search", {}))


# --------------------------------------------------------------------- tokens


def test_a_missing_variable_never_falls_back_to_another_token(monkeypatch, tmp_path):
    default = tmp_path / "default"
    default.write_text("ntn_other")
    monkeypatch.setattr(notion_api, "DEFAULT_TOKEN_FILE", str(default))
    monkeypatch.delenv("SYNTHETIC_TOKEN", raising=False)
    with pytest.raises(notion.NotionError, match="SYNTHETIC_TOKEN"):
        notion_api.read_token({"token_env": "SYNTHETIC_TOKEN"})
    monkeypatch.setenv("SYNTHETIC_TOKEN", "ntn_mine\n")
    assert notion_api.read_token({"token_env": "SYNTHETIC_TOKEN"}) == "ntn_mine"


def test_a_malformed_token_file_is_refused_without_showing_it(tmp_path):
    token_file = tmp_path / "token"
    for content in ("ntn_first\nntn_second", "ntn_a b", "ntn_è", ""):
        token_file.write_text(content, encoding="utf-8")
        with pytest.raises(notion.NotionError) as caught:
            notion_api.read_token({"token_file": str(token_file)})
        assert "ntn_" not in str(caught.value)


def test_a_token_repeated_by_an_error_reply_is_hidden(api):
    api.fail("^/x", lambda: api.error(400, "validation_error", message="bad ntn_secret"))
    with pytest.raises(notion.NotionRefused) as caught:
        notion_api.call("ntn_secret", "GET", "/x")
    assert "ntn_secret" not in str(caught.value) and caught.value.status == 400
