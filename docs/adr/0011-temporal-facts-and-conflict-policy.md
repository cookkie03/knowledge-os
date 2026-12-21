# 11. Temporal facts and the conflict policy

Date: 2026-12-14
Status: Accepted. Direction for issues #38 and #12.

## Context

Issue #38 asks dreaming to handle updates, contradictions and invalidation
over time, taking Graphiti as a reference. Graphiti stores four timestamps on
each fact (valid and invalid time in the world, created and expired time in
the store). It invalidates old facts instead of deleting them, and it always
lets the newest information win. Issue #38 forbids recency as an absolute
criterion and wants ambiguous cases reviewed. See section 7 of
[graph-augmented-retrieval.md](../research/graph-augmented-retrieval.md).

Today a fact has `created_at`, `updated_at` and a status (`candidate`,
`active`, `superseded`, `retired`), and every transition is in `fact_events`.
Dreaming promotes candidates on evidence and only reports similar facts.

A "clear contradiction" can be wrong in three ways: the two facts apply to
different scopes, the classifier is wrong (small models are weakest exactly
here), or the newer record describes an older reality (an old export imported
today). Replacing an active fact silently risks agents reading a wrong fact
for weeks. Doing nothing until a review risks agents reading a stale fact as
certain.

## Decision

1. **Facts stay the single source of truth.** The graph (ADR 10) reflects
   facts and documents and never holds facts of its own.
2. **Valid time.** Facts gain two nullable columns, `valid_from` and
   `valid_to`: when the statement holds in the world. Empty means unknown or
   still valid. Record time is not duplicated: it is `created_at` plus the
   `fact_events` history, and `superseded`/`retired` already mark expiry.
   This is an additive schema change, approved by the owner.
3. **Conflict kinds** follow #38: contradiction, update, supersession,
   retraction, duplicate/reinforcement.
4. **The middle-way policy** for a fact contradicted by newer information:
   - *At once, always*: the older fact stays `active` but becomes
     **contested**. `recall` and `search` return it together with the
     contradicting fact and the source and date of each, so an agent never
     sees only the older fact as certain. "Contested" is derived from an open
     conflict proposal; it is not a new status value.
   - *Automatic supersession* happens only when all of these hold: the same
     subject and the same scope, the newer fact has an explicit and later
     `valid_from`, and it comes from a confirmed source (the owner, or an
     agent calling `remember` with `confirmed=true`). The history is kept.
   - *Everything else* becomes a proposal for review, and the fact stays
     contested meanwhile.
   - Duplicate/reinforcement is applied automatically, as today, by raising
     the evidence count.
   No job ever deletes or merges facts, and none changes an active fact
   outside the automatic-supersession rule.
5. **Review.** Proposals live in their own table with their evidence and
   sources. They are reviewed with a new `kos review` command, approved by
   the owner as an addition to the CLI contract, and later in the monitoring
   UI, which reads the same table.
6. **A resumable dreaming job.** The job keeps a checkpoint in `meta` (the
   last generation or `ingested_at` it processed) and keys every result by
   its input, process version and model, so a restart neither repeats nor
   loses work. Each cycle writes a report of its inputs, decisions, duration
   and errors.

## Consequences

- Deterministic dreaming keeps working with no model at all. The local model
  of ADR 12 only adds proposals and classifications.
- `recall` output gains contested markers. These are additive fields; the
  tool arguments do not change.
- Graphiti's "newest wins" rule is deliberately not adopted.
