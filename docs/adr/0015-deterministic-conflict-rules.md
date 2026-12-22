# 15. How conflicts between facts are detected without a model

Date: 2026-12-22
Status: Accepted within the policy of ADR 11 (issues #38 and #30).

## Context

ADR 11 fixes the policy: a contradicted fact becomes contested at once, only a
narrow rule supersedes automatically, everything else waits for review. It does
not say how a program recognises "the same subject" in a free sentence, nor
where the dates come from when the arguments of the MCP and CLI commands do not
change.

Embedding similarity cannot answer the first question. Measured with the
default model (`qwen3-embedding:0.6b`, 512 dimensions) on synthetic pairs:

| Pair | Cosine |
|---|---|
| "The API port is 8080" / "The API port is 9090" | 0.964 |
| "Backups run every night at two" / "Backups run nightly at 2 am" (same) | 0.944 |
| "The API port in staging is 8080" / "... in production is 8080" (both true) | 0.895 |
| "The API port is 8080" / "The API port is 9090 since 2026-05-01" | 0.892 |
| "The project uses tabs" / "The project does not use tabs" | 0.858 |
| "The default editor is vim" / "The default editor is helix since 2026-05-01" | 0.800 |
| "The staging server is Debian" / "The staging server is offline since 2026-05-01" (both true) | 0.736 |

Real contradictions fall below the near-duplicate threshold (0.92), and pairs
that are both true overlap with them, so no threshold separates the two.

## Decision

1. **Valid time is a pair of days**, `valid_from` (first day the statement
   holds) and `valid_to` (first day it no longer does). An empty date is never
   filled with the record date. Dates come from the caller inside the program,
   or from the statement when a phrase at its start or end dates the whole
   sentence: "since 2026-05-01", "until 2026-06-01", "dal 2026-05-01".
2. **Two facts are compared** when they have the same scope and periods that may
   overlap, and one of these holds: similarity reaches the threshold; both have
   the form "subject is value" (also "subject: value") with the same subject of
   two words or more; or one is the negation of the other.
3. **Kinds.** An explicit later start makes an *update*; a later confirmed
   statement without a date, a *supersession*; "no longer", a *retraction*; the
   same words or added detail, a *duplicate*; the rest, including a start
   earlier than what was already recorded (a retroactive correction), a
   *contradiction*. When both facts are dated, the order is that of the world
   and not of recording, so an old export imported today does not win.
4. **"The same subject" for the automatic rule** is stricter: the form "subject
   is value", the same subject, and values that differ only in their numbers
   ("8080" and "9090", "7 days" and "30 days"). The start must have arrived, and
   the newer fact must have no end date. "The default editor is helix since
   2026-05-01" is therefore an update to review, not an automatic change: the
   same form also fits "The staging server is offline".
5. **A decision is final for its pair.** The key of a proposal is the pair of
   facts, so a rejected proposal is not opened again.

## Differences from Graphiti

| | Graphiti | Knowledge OS |
|---|---|---|
| Unit | edge between entities, extracted by an LLM | sentence stated by the owner or an agent |
| Record time | created/expired on the edge | `created_at` plus the event history |
| Conflict found by | an LLM at write time | rules at write time; a model only at night, if enabled |
| Outcome | the newest information invalidates the old | contested, then review; automatic only under the rule above |
| Store | a graph database | the same SQLite file |

## Consequences

- Wrong automatic changes are unlikely, at the cost of more proposals to review.
- Contradictions phrased differently and below the threshold are missed.
  Finding them needs a model that reads both sentences.
- A pair can be contested although both facts are true ("offline" and
  "Debian"). One `kos review reject` settles it for good.
