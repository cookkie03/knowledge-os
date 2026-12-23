# 18. Small local models, chosen per task

Date: 2026-12-23
Status: Proposed. Amends point 2 ("Model") of ADR 12; the rest of ADR 12 stays.

## Context

ADR 12 names `qwen3.5:4b` as the default for the opt-in nightly jobs. The owner asked for smaller models, good in
Italian, that finish their work on a machine with a few gigabytes of free memory without putting it at risk.

The installed models were measured on synthetic Italian, English and mixed cases:
[small-local-models.md](../research/small-local-models.md). Three results decide:

- **The 4B does not fit.** It takes 3.6 GB; the check of ADR 13 asks for 5.1 GB, and about 2.7 GB are available (3.9
  without the embedding model). Started with a smaller margin, it contributed to exhausting the memory of the machine,
  which had to restart.
- **The models that fit are not good enough** to decide on conflicts or to write facts.
- **The questions matter as much as the model.** The first question of the conflict classifier hid every real conflict,
  from the 4B too.

## Decision

1. **No default model.** `llm.model` stays empty and the switches stay off. `qwen3.5:4b` is no longer the default of
   ADR 12.
2. **Per task, on a machine like this one:**

   | Task | Choice today | Why |
   |---|---|---|
   | Conflicts | none good enough: deterministic rules (ADR 15) | best small model: 9 of 24 conflicts, and only with changed questions |
   | Fact extraction | none good enough: off | `tev1:0.8b` selects lines with 44% precision |
   | Entities and relations | none measured: deterministic graph (ADR 10) | no installed model that fits can extract them |
   | Text in images, descriptions | none measured: off | `glm-ocr` in F16 does not fit |
   | Speech | none good enough: off | Whisper base gets 17% of Italian words wrong on clean speech |

3. **The 4B stays an option** for a machine with at least 5.1 GB available. There it is worth it for facts (F1 98%,
   no false alarm). It is not yet worth it for conflicts, until the questions change.
4. **What a model must reach to become a default:** pass the check of ADR 13 here and, on this benchmark, in Italian as
   well as in English:
   - facts: precision of at least 90%, recall of at least 70%;
   - conflicts: at least 18 of 24 found, at most 2 of 36 false;
   - pages: at most 2% wrong characters on clean pages;
   - speech: at most 10% wrong words on clean Italian.
5. **What to measure next, in this order,** once the owner approves the downloads: `lfm3-omni:2b-q4_K_M` (2.0 GB), one
   model for every task; `lfm3:1.7b-q4_K_M` (1.1 GB), the smallest for text; then `glm-ocr:q8_0` (1.8 GB) and Whisper
   small (0.26 GB) for what the first does not do well. Prefer one model that is good enough everywhere to four that
   are each a little better.

## Consequences

- Nothing changes for installs: every feature keeps its deterministic path.
- The conflict classifier (#12) needs a change before any model can help: drop or rewrite its first question, and lower
  `conflict_similarity` from 0.75 to 0.70, which reads 22 of 24 real conflicts instead of 15. Both are proposals for
  that issue, not made here.
- `tev1:0.8b` flagged 22 of 24 passages holding a fact and none of the 12 others. It may later choose which passages an
  extraction model reads, if that model turns out slow.
- The thresholds rest on small synthetic sets. They can reject a model; real use has to confirm one.
