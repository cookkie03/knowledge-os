# 22. Knowledge pages are computed from the facts, not stored

Date: 2026-12-23
Status: Accepted by the owner on 2026-12-23 for #45 (tool, command, what is left out), for the first step of #44 and for
closing #43. The part on #46 is still **proposed**, and `gather_evidence` (#44) is **not approved**. Revises the table list that ADR 20 gave for #45.

## Context

Issue #45 asks for pages that gather what is known about a subject, cite their evidence, follow changes and can be
compared over time. ADR 20 expected tables for pages, versions and citations. Since ADR 21 they are not needed for the
first useful version, because the database already keeps everything such a page would show:

- the text, category and scope of a fact never change after it is stored; a correction is a new fact;
- every change of status or dates is in `fact_events`, and `known_at` already rebuilds the facts of any past day;
- conflicts are in `proposals`, with the day they were opened and decided;
- `fact_sources` holds the quotation, title and date of each source, and rows are never deleted.

A stored copy of this would only add a way to be out of date.

## Decision

**A page is computed each time it is read.** There is one page for each scope that has facts: one for the user
(`global`) and one for each project folder. No table, no model, no nightly job.

1. **Content.** The live facts of the scope, grouped by category (decisions, rules, preferences, habits and so on),
   newest first. Each is shown in its own words with its quotations, so Italian stays Italian and nothing is rewritten.
   Only the headings are fixed words.
2. **What is uncertain is kept apart:** contested facts with both sides, unconfirmed candidates, and facts that do not
   hold today because of their dates.
3. **Scope.** A project page has the facts of that folder and of the folders above it. Global facts stay on the user's
   page, and facts of other projects never appear. This is for relevance, not protection: `list_facts` shows every scope.
4. **State of each source**, checked while reading:

   | State | Meaning |
   |---|---|
   | `current` | the document is indexed and still contains the quotation |
   | `changed` | the document is indexed, but the quotation is no longer in it |
   | `gone` | the document is no longer indexed |

   The whole document is checked, not the chunk hash: a session that goes on has its last chunk cut again, which would
   raise false alarms. A changed source does not change the fact. It tells the reader to check.
5. **Versions are days.** `at` shows the page as it was at the end of a day. `since` lists what changed after a day:
   facts added, confirmed, replaced (old and new), merged, withdrawn or given other dates, sources added, conflicts
   opened and closed. The state of a source is known only for today.
6. **Nothing to refresh or roll back.** The page follows the facts at once. A wrong page is corrected by correcting the
   fact with `kos review` or `kos facts`, which keep the history.

## Contracts: what would be new

| New | Exactly | Without changing the contract |
|---|---|---|
| Table | **none** | – |
| MCP tool | `get_knowledge_page(scope="global", at=None, since=None)`, read-only | the agent calls `list_facts` and groups the result itself. It works today, but `list_facts` has no scope filter, no past day and no source state, and costs more tokens |
| CLI command | `kos pages` lists the pages; `kos pages SCOPE [--at DATE] [--since DATE] [--json]` shows one | `python -m knowledge_os.pages`, a module entry like `purge` (ADR 9). Same content, harder to discover |
| Field on existing tools | **none** | – |
| Configuration | **none** | – |

Both contracts were approved as written. The tool returns `scope`, `at`, `last_change`, `sections` (each with `category` and `facts`), `contested`, `candidates`,
`not_in_force`, `changes` (only with `since`), `omitted` and `other_pages` (scope and number of facts). A fact has the
fields of `list_facts`, and each of its sources also has `state`. To stay short it returns at most 50 facts with 2
sources each and 50 changes, and `omitted` counts the `facts` and `changes` left out; the command shows them all, with 5
sources each. Contested facts are the last to be left out. For a past day, `evidence`, `updated_at` and `superseded_by` are
absent, as in `kos facts --at`, and `state` is null.

**The alternative with tables** is not recommended now. It would be needed for pages with a title and a selection chosen by
a person, or a text that must be approved before it changes:

- `pages`: `id`, `name` (unique), `title`, `scope`, `categories`, `created_at`, `archived_at`;
- `page_versions`: `id`, `page_id`, `number`, `status` (draft, approved, rejected), `body`, `fact_ids`, `created_at`,
  `decided_at`, `decided_by`.

That is schema 6, plus commands to create, approve and roll back. It can be added later without undoing anything here.
Until then, a page written by hand can be a Markdown note in an indexed folder: it is searchable and keeps its links.

## What #45 asks, and what this covers

| Acceptance criterion | Covered |
|---|---|
| Pages can be created | **partly**: a page exists as soon as its scope has a fact; none is created by hand |
| Queried | **yes**, by scope; not by free topic |
| Refreshed | **yes**: always up to date |
| Diffed | **yes**, between a day and today, or between two days |
| Traced to source evidence | **yes**, for facts that have sources; a fact stored with `remember` has none and says so |
| Tests: changed and deleted sources, contradictions, stale pages, scoped access, bilingual content | **yes**; "stale" applies to a source, not to a page |

**Left out:** pages on a topic that crosses projects (needs the entities of #37); curated mental models; agent scopes;
configurable approval; a confidence number for the page; text written by a model.

About approval: a page changes only when a fact does. Most facts pass through review, but not all: an agent can store one
as confirmed by the user, enough evidence promotes a candidate, and the automatic rule of ADR 11 replaces a dated value.
`since` shows all three.

**Known limits.** A session in a separate worktree has that folder as its project, so its facts get a page of their own.
Sources recorded by the upgrade to schema 5 carry the day of the upgrade, so earlier days show those facts without
them. A fact withdrawn by mistake must be stored again, and starts without its old sources.

## #44, Reflect: measure before adding a tool

The calling agent is already the strong model (ADR 20), and can already search several times. So the first step changes no
contract:

1. extend the server's instructions, which are not a frozen contract: split the question, look for each part, read both
   sides of a conflict, cite, and say what was not found;
2. write a synthetic Italian and English set of questions, some without an answer, and compare one search with several.
   Whether the right passages are found can be measured without a model.

| If the measure shows a gain | Exactly | Without changing the contract |
|---|---|---|
| MCP tool | `gather_evidence(question, parts=None, scope=None)`, read-only: at most 5 parts and 2 searches each; returns for each part its facts, passages, sources and conflicts, and `not_found` | step 1 alone |
| Table, command | **none** | – |

**Covered:** citations that resolve, fast search unchanged, and an evaluation of the evidence found. **Not covered:** the
correctness of the written answers and of abstention, which needs runs with a model; a loop run by a local model, which
waits for ADR 18.

## #46, banks: separate installs now, a few exclusions (proposed, not decided)

Two spaces that never mix are possible today: another configuration file (`KOS_CONFIG`) with its own `data_dir` is another
database. It has to be registered with the agent and scheduled by hand. That separation is stronger than a filter in
one file, where a single forgotten query is a leak.

| New | Exactly | Without changing the contract |
|---|---|---|
| Configuration | `[memory] never_learn_from = [folders]` and `never_learn_about = [words]`, read by the rules and by the model step | reject the proposals in `kos review` |
| Table, MCP tool, command | **none** | a guide section on the second install |

**Covered:** isolation, unchanged default behaviour, no migration, and the exclusions among the directives.
**Not covered:** routing between named banks, searches across them, fallback when one is missing, priorities,
retention periods and dispositions. Named banks would need a `bank` column on `sources` and `facts` and an optional
`bank` argument on every MCP tool and on the commands that read or write memory. They are worth it only for a real second
context that must also be searched together with the first.

## #43: what is done after #69, #70 and #72

| Acceptance criterion | State |
|---|---|
| Fixtures in Italian and English: facts, experiences, repeated evidence, contradictions, corrections, failures | **met** |
| Dates | **met for written dates** ("dal 2026-05-01"); "da maggio" is not read |
| Entities | **missing**: needs the tables of ADR 10, the same work as #37 |
| Every memory is traceable | **met for facts learned from sessions**; not for `remember`, which does not know its session |
| Repeated runs are idempotent | **met**, also after an interruption |
| False merges are measurable | **met**: a test counts them, and only identical words merge |

From its scope, relationships are also missing (#37), only sessions indexed after the switch was turned on are read, and
observations of agents and guesses are kept apart only in part (ADR 20). If entities and relationships are left to #37,
where they are already asked for, what remains are limits written down in ADR 20 and 21, and #43 can be closed.

## The owner's answers, 2026-12-23

| Question | Answer |
|---|---|
| 1. #45: pages computed on each read, one for the user and one for each project, without tables | yes |
| 2. #45: the MCP tool `get_knowledge_page` | yes |
| 3. #45: the command `kos pages` | yes |
| 4. #45: close it with this, and move topic pages and curated models to a new issue | yes |
| 5. #44: instructions and a measure first; ask for `gather_evidence` only if it helps | yes |
| 6. #46: separate installs and two exclusion settings, no named banks | **not answered yet** |
| 7. #43: leave entities and relationships to #37 and close it | yes |
