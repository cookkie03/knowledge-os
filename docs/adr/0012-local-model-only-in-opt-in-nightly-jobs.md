# 12. The local model runs only in opt-in nightly jobs

Date: 2026-12-14
Status: Accepted. Refines the LLM policy of issue #1 for issues #12, #37 and #38.
Point 2 (the model) is amended by ADR 18.

## Context

Issue #1 allows a local model of about 4B parameters only in asynchronous
nightly jobs, with JSON output validated against a schema and a
deterministic fallback. ADR 2 measured tens of seconds per call on the target
machine (6-core CPU, no GPU, 13 GiB RAM shared with other services), so one
call per chunk is out of reach. Three features could use the model: conflict
classification (#12), extraction of candidate facts from new conversations
(#38), and entity/relation extraction for the graph (phase 2 of ADR 10).

## Decision

1. **Off by default; the owner turns it on by hand.** A `llm` section in the
   configuration has a master switch `enabled: false` and one switch for each
   task: `conflicts`, `facts` and `graph`, all off. The switch controls only
   the model-assisted part of the nightly job. Search, `remember`, `recall`,
   deterministic dreaming and the deterministic graph work the same whether
   it is on or off.
2. **Model.** `qwen3.5:4b` through the existing Ollama service by default.
   The model name, the URL and the reasoning ("thinking") mode are all
   configurable, and reasoning is off by default.
3. **When.** Only inside the nightly job, after ingest and embedding, so it
   does not compete with the embedder. When enabled, running `kos dream` by
   hand does the same work; no new flags. Never during the day on its own,
   never in the query path, never inside `remember` or `recall`.
4. **Budget and safety.**
   - A time budget per night, 60 minutes by default. Unfinished work stays
     queued for the next night.
   - The job does not start, or stops, when free memory is below the model's
     size plus a margin.
   - It runs at low priority.
   - When time is short, the order is: conflicts, then facts, then graph.
5. **Scope.** The model works only on documents and facts that arrive after
   it is enabled. There is no automatic backfill; a backfill command is out
   of scope.
6. **Output.** Every call returns JSON validated against a schema, with
   references to its evidence. A timeout, invalid output, low confidence or
   an unavailable model falls back to the deterministic rule, or sends the
   case to review (ADR 11).

## Consequences

- Installs without a capable machine lose nothing: every feature has a
  deterministic path.
- Work per night is bounded by the time budget rather than by the backlog, so
  a large import is processed over several nights.
