# 20. Learning from sessions: rules first, a person decides

Date: 2026-12-23
Status: Proposed. Covers issue #43 and the order of #44 to #47.

## Context

Issue #43 asks for a pipeline like Hindsight's *Retain*: learn structured memories from conversations, each tied to its
evidence. Much of it was built for #38, #11 and #12. The machine is small, the owner writes mostly in Italian, jobs may
be slow but must always finish, and no local model may run at night until its memory is bounded (ADR 18). So the part
that learns must work without a model.

## What #43 asks, and where we are

| Asked | State |
|---|---|
| Asynchronous, incremental, resumable, idempotent | **covered**: nightly `kos dream`, a position saved with each result |
| Candidate, active, superseded; append-only history; no silent merge | **covered** (ADR 11, 15) |
| Known statements, updates and contradictions | **covered**: at acceptance, by rules; missed when phrased very differently |
| Review queue | **covered**: `kos review` and the dashboard |
| Local model through a provider, opt-in, with budgets | **covered** (ADR 12, 13); off until its memory is bounded |
| Deterministic baseline for extraction | **was missing, added here** |
| Exact spans in document and chunk | **was missing, added here**: `start` and `end` in the chunk |
| Preferences, decisions, experiences told apart | **was missing, added here**: the category of the fact |
| Claims, agent observations and hypotheses told apart | **partly**: only the user's words are read here; what an agent infers is a *candidate* through `remember`; guesses ("forse", "I think") are dropped |
| Repeated evidence | **covered** since ADR 21; before, only on an open proposal |
| From a stored fact back to its sources | **covered** since ADR 21; before, in three steps and not over MCP |
| Dates of events | **partly**: only written dates ("dal 2026-05-01"); not "da maggio" or "last week" |
| Entities and relationships | **missing**: needs the tables of ADR 10, issue #37 |
| Other sources (exported chats, notes) | **missing**: only agent sessions are read |

**Not worth doing on a small PC:**

- a model reading every message: the backlog would take weeks (ADR 2, 12);
- keeping the assistant's words as "agent experiences": they are long, often wrong, and already searchable as documents;
- merging statements that merely resemble each other: no similarity threshold separates them from contradictions
  (ADR 15);
- a confidence number for the rules: it would be invented. The reviewer sees the exact words.

## Decision

1. **Rules read new sessions.** `cues.py` takes a sentence of the user when its own words announce something durable, in
   Italian or English: "abbiamo deciso", "I always use", "ricordati che", "d'ora in poi". Questions, conditions, guesses,
   temporary statements, other people's words and sentences that point elsewhere ("preferisco la seconda") are left out.
2. **The sentence is stored as written.** Nothing is rewritten, so nothing can be distorted.
3. **What is found is a proposal**, with category, project, quotation, position and session. "In questo progetto" suggests
   the project scope. A person accepts or rejects it.
4. **One recorder.** `retain.record` serves the rules and the model, so their evidence has the same form, and the
   model does not propose again a sentence that the rules already took.
5. **It always finishes.** There is one small transaction per chunk. Reading pauses while 50 proposed facts are undecided,
   and goes on from the same place afterwards.
6. **Off by default**: `[memory] learn_from_sessions = false`. It starts from what arrives after it is turned on (ADR 12).

## Measures

- On the 36 synthetic passages of the model benchmark: 13 of 30 facts, none wrong, nothing from the 12 empty passages.
  These passages were known while the rules were written, so real recall is probably lower.
- On the agent sessions of one real index (counts only): 15 statements in 428 sessions. The queue stays small, and so
  does the harvest. Precision on real sessions has not been measured.
- `test_only_the_same_words_are_merged` counts false merges: none, because only identical words (ignoring case) merge.

The rules are a floor. On the same passages the present model step finds 20 of 30 with a 4B model, and it uses the
same path.

## What the owner is asked, in order of value

None of this is done here. Points 1 and 2 were approved and are done in ADR 21.

1. **Schema:** a table `fact_sources` (fact, document, chunk, quotation, position, date, proposal). It gives a fact its
   sources directly, lets repeated evidence reach stored facts, and shows what a changed document touches. #44 and #45
   both need it.
2. **MCP and CLI output:** a `sources` list on each fact returned by `recall` and `list_facts`. No new argument.
3. **Default:** `learn_from_sessions = true`, after some weeks of use.
4. **Schema:** the entity and relation tables of ADR 10, under #37.
5. **Command:** a bounded `kos learn --since DATE` for sessions already indexed. ADR 12 leaves backfills out.

## What comes next

Order: `fact_sources`, then #45, #44, #46. #47 is independent and its first step can go in parallel.

**#45, mental models and living pages, first.** A page is a view derived from facts and passages: "decisions of this
project", "how the user works". Templates are enough at first: group the accepted facts by scope and category, cite
each one, show conflicts, and mark the page stale when a cited fact or document changes. That is cheap, exact and
bilingual, because it quotes. A model could later write an introduction, never the content. It needs: tables for
pages, their versions and their citations; a `kos pages` command (list, show, refresh, diff, rollback); one read-only MCP
tool; no model. (ADR 22 proposes a first version without tables.)

**#44, Reflect, second.** The loop needs a model that reasons and abstains, and none measured so far does that here in
a usable time. But the agent that calls Knowledge OS is already a strong model. So the first step is a tool that gathers
evidence within a fixed budget: search, follow the citations and conflicts, search again for what is missing, and
return a dossier with sources, dates, contradictions and an explicit "not found". The agent writes the answer. A local
model could do that offline as a background job later. It needs: one MCP tool and `kos reflect`; no schema beyond
`fact_sources`; a bilingual evaluation with unanswerable questions; for the offline version, a model approved under
ADR 18.

**#46, banks and directives, third.** Scopes already separate projects. Named banks touch every query, and a filter
forgotten in one place is a leak, so they are worth it only for a real second context, such as work and personal. The
useful small part is directives: what to retain, what to exclude and for how long, read by the rules as plain
configuration, never as instructions to a model. Dispositions change how an answer is written, which is the agent's
job, so they are left out. It needs: a decision on what "isolated" promises in one file without access control; for
banks, a `bank` column on sources and facts and an optional argument on the MCP tools and commands; no model.

**#47, multimodal, in parallel by steps.** Office files, PDF, HTML, e-books and notebooks are already converted to text;
images, audio and video are not, and a passage does not say its page or slide. The first step is that location, which
needs no model and helps every citation. Then text in images, then speech, each with its own switch and in the
background. Search by image or sound comes last: it needs a second vector index. It needs: a location column on the link
between document and chunk; downloads to be approved. `glm-ocr` needs 4.3 GB available, and the only good speech model
measured needs 6.7 GB, so neither starts before the memory fix.
