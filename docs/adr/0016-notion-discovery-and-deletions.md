# 16. Notion: one source per workspace, pages known by id, deletions confirmed

Date: 2026-12-22
Status: Proposed. Issue #40.

## Context

The Notion source listed pages with `/search` and used their address as
identity. The official documentation (read on 2026-12-22) contradicts both:

- search "can't provide a complete inventory", lags behind edits, and its
  results can change while they are paged. A page missing from the listing was
  deleted from the index;
- page addresses are "for people to open, not stable identifiers": they
  contain the title, and their domain changed in June 2026. A rename, or the
  next change of format, looked like a deletion plus an addition;
- an integration token belongs to one workspace, and it sees only the pages
  shared with it.

## Decision

1. **One source is one token, so one workspace.** Several workspaces are
   several sources, each with its own token, status and deletions. A source
   can be narrowed with `include_pages` and `exclude_pages` (addresses of pages
   or databases, with everything under them; exclusion wins).
2. **Discovery is search plus a query of every database.** Rows come from
   `/data_sources/<id>/query`, which Notion recommends for them.
3. **A page is recognised by its id.** A document keeps the uri it was first
   stored with, so nothing is migrated and no schema changes; the current
   address is in its metadata.
4. **An absence is confirmed before it deletes.** The adapter gets the indexed
   uris (`scan_indexed`, an optional adapter function) and looks up each page
   the listing lacks. Only "not found" (deleted or no longer shared), the
   trash, or being outside the chosen areas removes a document. If not one
   indexed page is visible, the run fails and deletes nothing. If a chosen
   area is not visible, the run deletes nothing.
5. **An unreachable origin aborts the source** (`SourceUnavailable`): a revoked
   token or an outage found while loading stops the run instead of failing
   page after page. Documents already written stay; the next run continues.
6. **The flow is Notion to Knowledge OS only.** The adapter sends no request
   that writes, and the integration needs only the "Read content" capability.
   Writing to Notion would need its own decision: explicit destinations,
   confirmation of each write, idempotence and protection from sync loops.
7. **The API version is pinned to `2026-03-11`** with Markdown `v2`. From
   `2026-12-01` listings return only page titles by default, so moving there
   means asking for every property explicitly.

## Consequences

- A scan costs a few more requests: one per 100 pages, one or more per
  database, and one per page that seems to be gone.
- Pages indexed before this change keep their text until they are edited
  again; `kos ingest NAME --force` reads them all again.
- The `uri` of a renamed page shows its old title; the link still opens it,
  because Notion resolves the id at its end.
