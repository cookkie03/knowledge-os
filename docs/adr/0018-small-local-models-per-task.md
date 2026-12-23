# 18. Local models, chosen per task

Date: 2026-12-23
Status: Proposed. Amends point 2 ("Model") of ADR 12; the rest of ADR 12 stays.

## Context

ADR 12 names `qwen3.5:4b` as the default for the opt-in nightly jobs. The owner asked for smaller models, good in
Italian, that finish their work on a machine with a few gigabytes of free memory without putting it at risk.

The installed models were measured on synthetic Italian, English and mixed cases:
[small-local-models.md](../research/small-local-models.md). Four results decide:

- **No model of 1 to 2 GB is good enough** for any task. `lfm3:1.7b`, the best candidate on paper, was measured after
  the others and misses the bars of point 5: conflicts 15 of 24 found with 2 false; facts 31% precision and 87% recall
  with the prompt of the benchmark, 100% and 3% with the step of the product.
- **Larger models are good enough**, but they need 4 to 7 GB available, which this machine has only at quiet times.
- **`qwen3.5:4b` outgrows the check of ADR 13.** The prompt cache of llama-server adds about 105 MiB for each question,
  up to 8 GB. It is the likely cause of the restart of 22 December.
- **The questions matter as much as the model.** Rewording one question took the 4B from 0 to 14 conflicts of 24, and
  one check in the extraction step rejects 20 of its 26 facts.

## Decision

1. **No default model.** `llm.model` stays empty and the switches stay off. The deterministic path is what every install
   gets.
2. **No nightly job with a local model until its growth is bounded:** the night shift must unload a model that outgrows
   its estimate, or the prompt cache must be limited. This is a change to the product, not made here.
   Done in ADR 13, point 9, and tried with `lfm3:1.7b`: over 60 questions the model stayed under 1.3 GB, a reload costs
   about 7 seconds every 8 questions, and a question can be interrupted. The growth of a 4B model under these limits is
   still to be confirmed.
3. **After that, per task.** "Room needed" is for one question; a session needs 1 GB more for the prompt cache:

   | Task | Smallest model that is good enough | Room needed | State |
   |---|---|---|---|
   | Conflicts | `tev1:4b`: 21 of 24 found, none false | 6.7 GB | needs a provider for `/v1/systemone` |
   | Fact extraction | `qwen3.5:4b`: F1 98% with the prompt of the benchmark | 5.1 GB | the product step must change first: F1 6% today |
   | Entities and relations | `qwen3.5:4b`: entities 100%, relations 82% precision | 5.1 GB | the deterministic graph (ADR 10) stays the default |
   | Text in images | `glm-ocr`: no error on easy pages | 4.3 GB | to confirm on real scans |
   | Image descriptions | `qwen3.5:4b`: 13 of 13 elements | 5.1 GB | four pictures only |
   | Speech | `gemma4:e2b`: 2% wrong words in Italian, 18% in mixed speech | 6.7 GB | too large for this task alone; Whisper base is not good enough (17%) |

4. **If one model is offered, it is `qwen3.5:4b`,** as an option for machines with at least 6.1 GB available. It covers
   facts, entities and images with the least memory. It is not good enough for conflicts (14 of 24). `presence_penalty`
   must be 0 and `num_ctx` 4096, because its own defaults are meant for chat.
5. **What a smaller model must reach to replace it:** pass the check of ADR 13 at about 2.7 GB available and, on this
   benchmark, in Italian as well as in English:
   - facts: precision of at least 90%, recall of at least 70%;
   - conflicts: at least 18 of 24 found, at most 2 of 36 false;
   - pages: at most 2% wrong characters on clean pages;
   - speech: at most 10% wrong words on clean Italian.
6. **What to measure next,** once the owner approves the downloads: `lfm3-omni:2b-q4_K_M` (2.0 GB), one model for text,
   images and speech, with low expectations for text after the result of `lfm3:1.7b`; then `glm-ocr:q8_0` (1.8 GB) and
   Whisper small (0.26 GB) for what those do not do well.

## Consequences

- Nothing changes for installs: every feature keeps its deterministic path.
- Large models can run here only when the check finds room, so a night may pass without them. That is acceptable for
  background work, and the check must keep refusing the rest.
- `tev1:0.8b` flagged 22 of 24 passages holding a fact and none of the 12 others. It may later choose which passages a
  slower model reads.
- The sets are small and synthetic. They can reject a model; real use has to confirm one.
