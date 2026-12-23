# Small local models for the background jobs: measurements

Status: benchmark note, December 2026. Input for [ADR 18](../adr/0018-small-local-models-per-task.md).
Everything here is synthetic; the harness and the cases are in [`bench/small_models`](../../bench/small_models).

## How it was measured

- **Machine:** 6-core CPU, no GPU, 13 GiB of RAM shared with other services, much of the swap in use.
- **Cases:** 36 conversation passages (12 hold no fact), 60 pairs of facts, 24 sentences with entities, 6 pages,
  4 scenes, 12 recordings. The first three sets have as many Italian as English and mixed cases.
- **Scoring:** deterministic (expected words, labels, error rates). No model judges another.
- **Same code as the product:** the conflict task calls `classifier.judge`, the provider is `llm.OllamaModel`.
- **Memory** is the peak of the model's process, swapped pages included.
- **Room:** `background.py` decides (ADR 13): 1.3 times the size of the file plus a reserve of 1000 MB.

Small sets show large differences only: one case is about 2 points for conflicts and 3 for facts.

## What fits on this machine

About 2.7 GB were available when the runs were made, 3.9 GB with the embedding model unloaded.

| Installed model | What it is | File | Room needed | Outcome |
|---|---|---|---|---|
| `tev1:0.8b` | decision model (Qwen3.5 fine-tune), text | 0.83 GB | 2.0 GB | measured |
| `d1-omni:600m` | decision model, text and images, English speech | 0.85 GB | 2.1 GB | measured |
| Whisper tiny, base | speech recognition | 0.07, 0.14 GB | – | measured |
| `glm-ocr` (F16) | text recognition in images | 2.7 GB | 4.3 GB | @GLM@ |
| `qwen3.5:4b` | general, text and images | 3.3 GB | 5.1 GB | @QWEN@ |
| `gemma4:e2b` | general, text, images and audio | 4.6 GB | 6.7 GB | does not fit |
| `tev1:4b` | decision model, text | 4.6 GB | 6.7 GB | does not fit |

A decision model does not write: it gives a probability to each option of a closed question (`/v1/systemone`).

**The 4B run ended with the machine out of memory.** On 22 December `qwen3.5:4b` was started with an earlier version
of the harness, which asked for a margin of only 500 MB and looked at memory only between questions. The model took
3.6 GB. Calls went from 4 to 160 seconds, memory pressure became critical and the machine had to restart. Other
programs were running too, but this load was the largest one added. The harness now uses the check of ADR 13 and
interrupts a question in progress. The check would have refused this model.

## Conflicts between facts

With the two questions of the classifier. "Conflicts" are the contradictions and the updates.

| Model | Pairs | Conflicts found | False conflicts | Duplicates found | False duplicates | Median s | Peak |
|---|---|---|---|---|---|---|---|
| Deterministic rules (ADR 15) | 60 | 5/24 | 1/36 | 0/12 | 0/48 | 0 | – |
| `tev1:0.8b` | 60 | 0/24 | 0/36 | 8/12 | 0/48 | 3.3 | 1.3 GB |
| `d1-omni:600m` | 60 | 0/24 | 0/36 | 5/12 | 1/48 | 1.4 | 0.9 GB |
| `qwen3.5:4b` (interrupted) | 22 | 0/10 | 0/12 | 4/4 | 0/18 | about 4 per question | 3.6 GB |

**The first question hides the conflicts.** "Do they describe the same property of the same thing?" got "no" for every
real conflict from all three models, the 4B included: two ports of the same service are read as two different things.
The second question is then never asked. Leaving the first question out, on the stored answers:

| Model | Conflicts found | False conflicts | Duplicates found | Orders disagree |
|---|---|---|---|---|
| `tev1:0.8b` | 9/24 | 1/36 | 8/12 | 15/60 |
| `d1-omni:600m` | 9/24 | 15/36 | 5/12 | 11/60 |

**The similarity filter hides them too.** The classifier reads pairs above `conflict_similarity`:

| Threshold | Real conflicts read | Other pairs read |
|---|---|---|
| 0.75 (today) | 15/24 | 15/36 |
| 0.70 | 22/24 | 18/36 |
| 0.65 | 23/24 | 20/36 |

Asking directly for one of five classes (contradiction, update, duplicate, different scope, unrelated):

| Model | One choice, IT / EN / mixed | Four yes/no steps, IT / EN / mixed |
|---|---|---|
| `tev1:0.8b` | 48% (40 / 55 / 50) | 62% (65 / 60 / 60) |
| `d1-omni:600m` | 50% (50 / 50 / 50) | 30% (40 / 35 / 15) |

With the steps, `tev1:0.8b` recognises 12 updates of 12 but 3 contradictions of 12.

## Facts in conversations

| Model | Precision | Recall | F1 (IT / EN / mixed) | False alarms on empty passages | Valid JSON | Median s | Peak |
|---|---|---|---|---|---|---|---|
| `qwen3.5:4b`, writes the facts | 100% | 97% | 98% (95 / 100 / 100) | 0/12 | 100% | 12.9 | 3.6 GB |
| `tev1:0.8b`, selects the lines | 44% | 87% | 58% (67 / 60 / 46) | 0/12 | – | 2.6 | 1.3 GB |
| `d1-omni:600m`, selects the lines | 39% | 37% | 38% (35 / 50 / 24) | 1/12 | – | 1.5 | 1.0 GB |

- The 4B used the prompt of the benchmark, not the one of #11 (PR 62): @EXTRACTION@.
- It wrote 5 of the 10 facts of the English passages in Italian. The product should check the language or keep the quotation.
- `tev1:0.8b` picks too many lines, but it separates passages well: it flags 22 of the 24 with a fact (8/8 Italian,
  8/8 English, 6/8 mixed) and none of the 12 without. It could decide which passages a larger model reads.

## Entities and relations

@ENTITIES@

## Images

- Reading pages and describing images: @OCR@
- Which kind of image it is, `d1-omni:600m`: 7 of 10, but it called nothing a chart, a diagram or a table.
  It cannot route images.

## Speech

Word error rate on synthetic voices, clean and with background noise.

| Model | Italian, clean | Italian, noisy | Mixed, clean | Mixed, noisy | Median s for about 6 s of audio | Peak |
|---|---|---|---|---|---|---|
| Whisper tiny | 25% | 35% | 10% | 34% | 1.0 | 0.5 GB |
| Whisper base | 17% | 23% | 15% | 26% | 1.8 | 0.7 GB |

Numbers written as digits count as errors, so the true rates are a few points lower. Whisper base still breaks common
words. There is no English result: no English synthetic voice is installed and nothing was downloaded. A real recording
is harder than these.

## Candidates to download

None is installed or measured. Sizes come from the publishers' pages, read on 22 and 23 December 2026. "Room" is what
`background.py` would ask for.

| Model | Task | Download | Room | Licence | Italian |
|---|---|---|---|---|---|
| [`lfm3-omni:2b-q4_K_M`](https://ollama.com/library/lfm3-omni) | facts, conflicts, entities, images and speech in one model | 2.0 GB | 3.5 GB | LFM Open License 1.0 | text and speech |
| [`lfm3:1.7b-q4_K_M`](https://ollama.com/library/lfm3) | facts, conflicts, entities | 1.1 GB | 2.4 GB | LFM Open License 1.0 | yes |
| [`qwen3.5:2b-q4_K_M`](https://ollama.com/library/qwen3.5/tags) | the same, and images | 1.9 GB | 3.4 GB | Apache 2.0 | 201 languages declared |
| [`glm-ocr:q8_0`](https://ollama.com/library/glm-ocr) | text in images | 1.8 GB | 3.2 GB | to be checked | to be measured |
| [Whisper small, whisper.cpp q8](https://huggingface.co/ggerganov/whisper.cpp) | speech | 0.26 GB | – | MIT | yes |
| [Parakeet TDT 0.6b v3, int8](https://huggingface.co/csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8) | speech | 0.65 GB | – | CC BY 4.0 | yes |
| [GLiNER2.5 multi](https://huggingface.co/fastino/gliner2.5-multi-v1) | entities and relations, without generating | 1.15 GB | – | Apache 2.0 | multilingual |
| [mDeBERTa XNLI, quantized ONNX](https://huggingface.co/MoritzLaurer/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7) | contradiction between two sentences | 0.34 GB | – | MIT | yes |

- The LFM licence forbids commercial use by organisations with revenue of 10 million dollars a year or more.
- The publisher lists audio input of `lfm3-omni` in Ollama for macOS; on Linux it has to be tried.
- GLiNER needs PyTorch, and the Whisper, Parakeet and mDeBERTa files need a runtime: each is a new dependency to approve.

## Settings to keep in mind

`qwen3.5:4b` ships with `presence_penalty 1.5`, meant for chat. The benchmark set it to 0; `[llm] options` is empty by
default, so the product would use 1.5. Any model should get `num_ctx = 4096` as well, because the context takes memory.
