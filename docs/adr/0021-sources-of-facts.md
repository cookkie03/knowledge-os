# 21. Every fact cites its sources

Date: 2026-12-23
Status: Accepted by the owner (table `fact_sources` and `sources` in the MCP answers approved 2026-12-23). Issue #43.

## Context

A fact accepted from a session led back to it in three steps: event, proposal, JSON evidence. MCP did not show it, a
fact restated in later sessions gained nothing, and the evidence named chunks by row id, which SQLite may reuse after a
deletion. Issues #44 and #45 need citations that can be trusted.

## Decision

1. **Schema 5 adds one table, `fact_sources`.** A row holds the fact, the source and uri of the document, its title and
   date, the quotation, the hash of the chunk, the position of the quotation in it, the proposal and when it was
   recorded. One quotation of one document is recorded once per fact.
2. **A row is a citation with its own copy, not a link.** Rows are never deleted. The document is found by source and
   uri, the chunk by the hash of its text, so there are no row ids to go stale.

   | What happens | What the citation does |
   |---|---|
   | Document deleted, or its source purged | stays, with quotation, title and date; `document_id` is null |
   | Document indexed again, or back after a deletion | leads to it again |
   | Text changed or cut differently | stays as it was read; the chunk hash may match no chunk any more |
   | Fact superseded or retired | stays with that fact; the replacement does not inherit it, because it says something else |
   | Fact merged as a duplicate | the fact that stays receives a copy; the duplicate keeps its own |

   A purge therefore does not remove the sentences already accepted as facts, nor their quotations.
3. **Repeated evidence reaches stored facts.** When the rules (ADR 20) find a sentence already stored as a live fact that
   applies to the project, the session becomes one of its sources. It also adds one to the evidence, but only if the
   session began after the fact was last stated or confirmed, and the fact does not cite that session or chunk yet. A session
   without a known start never counts. What the model finds adds the source and never the count, because the model
   cannot change a fact (ADR 12). A candidate that reaches enough evidence is promoted on the next night, as before.
4. **`recall` and `list_facts` over MCP return `sources`**, at most 5 per fact, the last recorded first, with quotations of
   at most 300 characters. The arguments and the other fields do not change. Hooks, the CLI and the dashboard do not read
   the table.
5. **The upgrade is one transaction.** It creates the table, fills it and records version 5; an interruption leaves
   version 4. It applies the accepted proposals again, in order: a new fact brings its evidence, a duplicate gives its
   sources to the fact that stayed. A chunk recorded only by id is believed only if it still contains the quotation. A fact
   stored in another way gets no source: none was recorded, and none is guessed.

## Consequences

- An older program refuses the new database: "database schema 5 is newer than this program (4)". Going back means putting
  back a backup taken before the update; the guide says how.
- A fact stored with `remember` has no sources until a later session repeats it, because the tool does not say which
  session it was called from.
- The count is prudent: a true repetition inside a session that was already open is recorded and not counted.
