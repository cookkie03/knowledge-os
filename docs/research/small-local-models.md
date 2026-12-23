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
- **Room:** `background.py` decides (ADR 13): 1.3 times the size of the file plus a reserve of 1000 MB. Since #73 a
  session of questions needs another 1000 MB for the prompt cache, which the tables below do not include.
- **Ollama:** 0.40.25 for `lfm3:1.7b`, 0.40.12 for the other models.

Small sets show large differences only: one case is about 2 points for conflicts and 3 for facts.

## What fits on this machine

Available memory changes a lot during the day: 2.7 GB before the nightly sync, 5.7 GB with the embedding model loaded,
about 7 GB in a quiet moment.

| Installed model | What it is | File | Room needed | Peak measured |
|---|---|---|---|---|
| `tev1:0.8b` | decision model, text | 0.83 GB | 2.0 GB | 1.3 GB |
| `d1-omni:600m` | decision model, text and images, English speech | 0.85 GB | 2.1 GB | 1.1 GB |
| Whisper tiny, base | speech recognition | 0.07, 0.14 GB | – | 0.5, 0.7 GB |
| `lfm3:1.7b` (Q4_K_M) | general, text | 1.1 GB | 2.4 GB | 1.3 GB |
| `glm-ocr` (F16) | text recognition in images | 2.7 GB | 4.3 GB | 3.2 GB |
| `qwen3.5:4b` | general, text and images | 3.3 GB | 5.1 GB | 3.6 GB, then it grows |
| `gemma4:e2b` | general, text, images and audio | 4.6 GB | 6.7 GB | 5.1 to 5.9 GB |
| `tev1:4b` | decision model, text | 4.6 GB | 6.7 GB | 5.5 GB |

A decision model does not write: it gives a probability to each option of a closed question (`/v1/systemone`).
`llm.OllamaModel` does not call that endpoint today.

### A model can outgrow the check

llama-server, which Ollama runs, keeps a cache of old prompts of up to 8192 MiB. Its log shows about 105 MiB for each
question with `qwen3.5:4b`: 45 prompts took 4.7 GiB, and the process reached 8.7 GB. With `gemma4:e2b`, 110 prompts took
0.5 GiB. The check of ADR 13 estimates a model from the size of its file, so it does not see this growth.

This is the likely cause of an incident. On 22 December `qwen3.5:4b` ran with an earlier version of the harness, which
kept a margin of only 500 MB and looked at memory only between questions. The cache had passed 2.4 GiB, calls went from
4 to 160 seconds, memory pressure became critical and the machine restarted. Other programs were running too, and the
log does not name the cause of the restart.

The harness now uses the check of ADR 13, interrupts a question when memory runs short, and unloads a model that has
grown by more than 1000 MB. llama-server also has a setting for the size of this cache (`LLAMA_ARG_CACHE_RAM`); whether
Ollama passes it on was not tried.

### The limits of ADR 13, tried with a real model

`python -m bench.small_models.limits`, with `lfm3:1.7b` and the questions of the classifier and of fact extraction:

| What | Result |
|---|---|
| Growth without unloading, 60 questions | 1218 to 1597 MB: 6.4 MB for each question, the same as in the log of Ollama |
| Growth with the limits, 60 questions | never above 1276 MB; the model was unloaded every 8 questions |
| Loading the model again | 1.6 to 2.1 s with its file in the page cache, 23 s the first time |
| Cost of a reload in a session | about 7 s: 2 s of pause and a first answer 4.5 s slower (median 7.9 s, the others 3.4 s) |
| Interrupting a question | the call ended 4 ms after the watch acted; Ollama logged the end of the task within about half a second |

- The interruption was caused by an artificial threshold. A real shortage was not provoked.
- The check reserves 125 MB for each question, 20 times what this model needs. It asks for 3.4 GB before loading a model
  that uses 1.3 GB, so it is safe but refuses nights that would fit.
- `qwen3.5:4b` was not tried again: the check asked for 6.1 GB, and after two waits of 20 minutes 5.4 and 4.8 GB were
  available. Its 105 MB for each question are still those of Ollama 0.40.12.
- An embedding job of the live service ran during part of these measurements, so times are approximate.

## Conflicts between facts

With the two questions of the classifier (`classifier-2`). "Conflicts" are the contradictions and the updates.

| Model | Right, IT / EN / mixed | Conflicts found | False conflicts | Duplicates found | False duplicates | Median s | Peak |
|---|---|---|---|---|---|---|---|
| Deterministic rules (ADR 15) | 55 / 50 / 40% | 5/24 | 1/36 | 0/12 | 0/48 | 0 | – |
| `d1-omni:600m` | 50 / 50 / 40% | 0/24 | 1/36 | 5/12 | 1/48 | 2.1 | 1.0 GB |
| `tev1:0.8b` | 70 / 65 / 65% | 9/24 | 0/36 | 8/12 | 0/48 | 4.9 | 1.3 GB |
| `lfm3:1.7b` | 55 / 55 / 65% | 15/24 | 2/36 | 11/12 | 1/48 | 13.5 | 1.4 GB |
| `gemma4:e2b` | 70 / 85 / 65% | 12/24 | 0/36 | 8/12 | 0/48 | 9.1 | 5.9 GB |
| `qwen3.5:4b` | 85 / 65 / 70% | 14/24 | 2/36 | 10/12 | 0/48 | 18.4 | 6.2 GB |
| `tev1:4b` | 90 / 80 / 95% | 21/24 | 0/36 | 8/12 | 0/48 | 20.8 | 5.5 GB |

The times of the two small decision models include reloading the model for each pair, so they are too high. Decision
models got the same questions in the form they need, not the exact text of the classifier.

`lfm3:1.7b` finds 4 of 8 conflicts in Italian, 4 of 8 in English and 7 of 8 in mixed pairs. It has no verdict for 16 pairs,
11 of them unrelated facts, because its answer changes with the order of the two.

**The first question used to hide the conflicts.** The older wording ("the same property of the same thing?") got "no"
for two values of one property. Conflicts found with it: `qwen3.5:4b` 0, `gemma4:e2b` 3, both `tev1` models 0. Using
only the second question, in both orders, `tev1:4b` finds 23 of 24 with no false conflict and `tev1:0.8b` 11 of 24 with
one.

**The similarity filter hides them too.** The classifier reads pairs above `conflict_similarity`:

| Threshold | Real conflicts read | Other pairs read |
|---|---|---|
| 0.75 (before) | 15/24 | 15/36 |
| 0.70 (today) | 22/24 | 18/36 |
| 0.65 | 23/24 | 20/36 |

Asking directly for one of five classes (contradiction, update, duplicate, different scope, unrelated):

| Model | One choice, IT / EN / mixed | Four yes/no steps, IT / EN / mixed |
|---|---|---|
| `d1-omni:600m` | 50% (50 / 50 / 50) | 30% (40 / 35 / 15) |
| `tev1:0.8b` | 48% (40 / 55 / 50) | 62% (65 / 60 / 60) |
| `tev1:4b` | 90% (85 / 90 / 95) | 68% (70 / 70 / 65) |

`lfm3:1.7b`, which generates the class, is right in 43% (30 / 45 / 55) and calls most contradictions something else.

With one choice, `tev1:4b` gets every conflict and every duplicate right in 10.6 seconds. Its 6 errors are unrelated
facts called "different scope", which has the same effect: both facts are kept.

## Facts in conversations

| Model and prompt | Precision | Recall | F1 (IT / EN / mixed) | Empty passages with a false fact | Median s | Peak |
|---|---|---|---|---|---|---|
| `qwen3.5:4b`, prompt of the benchmark | 100% | 97% | 98% (95 / 100 / 100) | 0/12 | 12.9 | 3.6 GB |
| `gemma4:e2b`, prompt of the benchmark | 96% | 90% | 93% (95 / 90 / 94) | 1/12 | 5.8 | 5.1 GB |
| `lfm3:1.7b`, prompt of the benchmark | 31% | 87% | 46% (45 / 47 / 46) | 11/12 | 12.7 | 1.3 GB |
| `lfm3:1.7b`, step of the product (`extraction-4`) | 100% | 3% | 6% (0 / 0 / 20) | 0/12 | 3.7 | 1.3 GB |
| `gemma4:e2b`, step of the product | 79% | 37% | 50% (40 / 57 / 53) | 3/12 | 6.1 | 5.3 GB |
| `qwen3.5:4b`, step of the product | 100% | 3% | 6% (0 / 18 / 0) | 0/12 | 12.4 | 5.3 GB |
| `tev1:4b`, selects the lines | 59% | 100% | 74% (76 / 69 / 78) | 0/12 | 15.1 | 5.5 GB |
| `tev1:0.8b`, selects the lines | 44% | 87% | 58% (67 / 60 / 46) | 0/12 | 2.6 | 1.3 GB |
| `d1-omni:600m`, selects the lines | 39% | 37% | 38% (35 / 50 / 24) | 1/12 | 1.5 | 1.0 GB |

Every generated answer was valid JSON.

**`lfm3:1.7b` cannot tell a lasting fact from the rest.** With the prompt of the benchmark it also reports facts in 11
of the 12 passages that hold none. With the step of the product it answers with an empty list for 21 of the 24 passages
that hold a fact. That is the model itself: it proposed only 6 statements, so the checks had little to reject.

**The checks of the product step rejected good facts** (`extraction-2`, the version `qwen3.5:4b` and `gemma4:e2b` were
measured with here; later versions no longer ask the first question below). `qwen3.5:4b` proposed 26 facts from the
passages that hold one. The question "Will this statement still be true and useful to know in six months?" rejected 20
of them, an allergy and a house rule for backups among them; the question on the quotation rejected 5; 1 was left. The
prompt of the benchmark asks for lasting facts in the first question and has no second one.

- With the prompt of the benchmark, the 4B wrote 5 of the 10 facts of the English passages in Italian. The product step
  already drops a translated statement.
- `tev1:0.8b` picks too many lines, but it separates passages well: it flags 22 of the 24 with a fact (8/8 Italian,
  8/8 English, 6/8 mixed) and none of the 12 without. It could decide which passages a larger model reads.

## Entities and relations

| Model | Entities, F1 | Entity and type, F1 | Relations, precision / recall | Relations, F1 (IT / EN / mixed) | Median s | Peak |
|---|---|---|---|---|---|---|
| `gemma4:e2b` | 100% | 88% | 90 / 87% | 90 / 84 / 90% | 4.8 | 5.5 GB |
| `qwen3.5:4b` | 100% | 92% | 82 / 77% | 84 / 84 / 70% | 16.6 | 3.7 GB |
| `lfm3:1.7b` | 98% | 80% | 54 / 43% | 70 / 13 / 53% | 6.4 | 1.3 GB |

The two larger models invented no entity in the 6 sentences without one; `lfm3:1.7b` did in one. The sentences are short
and clear; real ones are harder.

## Images

| Model | Wrong characters, clean / scanned | Elements named in 4 pictures | Median s, page / picture | Peak |
|---|---|---|---|---|
| `glm-ocr` | 0% / 0% | 8/13 | 13.8 / 17.3 | 3.2 GB |
| `gemma4:e2b` | 0% / 0% | 12/13 | 8.7 / 11.4 | 5.8 GB |
| `qwen3.5:4b` | 0% / 0% | 13/13 | 31.1 / 31.7 | 3.9 GB |

The pages are three short printed texts, clean and with a simulated scan. They are too easy to rank the models: real
scans, tables and handwriting were not tried. `d1-omni:600m` told the kind of image in 7 cases of 10, but never
recognised a chart, a diagram or a table, so it cannot route images.

## Speech

Word error rate on a synthetic Italian voice, clean and with background noise.

| Model | Italian, clean | Italian, noisy | Mixed, clean | Mixed, noisy | Median s for about 6 s of audio | Peak |
|---|---|---|---|---|---|---|
| Whisper tiny | 25% | 35% | 10% | 34% | 1.0 | 0.5 GB |
| Whisper base | 17% | 23% | 15% | 26% | 1.8 | 0.7 GB |
| `gemma4:e2b` | 2% | 0% | 18% | 15% | 3.9 | 5.9 GB |

Numbers written as digits and compound words written apart count as errors, so the true rates are a few points lower.
There is no English result: no English synthetic voice is installed and nothing was downloaded. A real recording is
harder than these six sentences.

## Candidates to download

None of these was measured. Sizes come from the publishers' pages, read on 22 and 23 December 2026. "Room" is what
`background.py` would ask for.

| Model | Task | Download | Room | Licence | Italian |
|---|---|---|---|---|---|
| [`lfm3-omni:2b-q4_K_M`](https://ollama.com/library/lfm3-omni) | facts, conflicts, entities, images and speech in one model | 2.0 GB | 3.5 GB | LFM Open License 1.0 | text and speech |
| [`qwen3.5:2b-q4_K_M`](https://ollama.com/library/qwen3.5/tags) | the same, and images | 1.9 GB | 3.4 GB | Apache 2.0 | 201 languages declared |
| [`glm-ocr:q8_0`](https://ollama.com/library/glm-ocr) | text in images | 1.8 GB | 3.2 GB | to be checked | to be measured |
| [Whisper small, whisper.cpp q8](https://huggingface.co/ggerganov/whisper.cpp) | speech | 0.26 GB | – | MIT | yes |
| [Parakeet TDT 0.6b v3, int8](https://huggingface.co/csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8) | speech | 0.65 GB | – | CC BY 4.0 | yes |
| [GLiNER2.5 multi](https://huggingface.co/fastino/gliner2.5-multi-v1) | entities and relations, without generating | 1.15 GB | – | Apache 2.0 | multilingual |
| [mDeBERTa XNLI, quantized ONNX](https://huggingface.co/MoritzLaurer/mDeBERTa-v3-base-xnli-multilingual-nli-2mil7) | contradiction between two sentences | 0.34 GB | – | MIT | yes |

- The LFM licence forbids commercial use by organisations with revenue of 10 million dollars a year or more.
- The LFM3 models need Ollama 0.40.13 or later on Linux.
- GLiNER needs PyTorch, and the Whisper, Parakeet and mDeBERTa files need a runtime: each is a new dependency to
  approve.

## Settings to keep in mind

`qwen3.5:4b` ships with `presence_penalty 1.5`, meant for chat. The benchmark set it to 0; `[llm] options` is empty by
default, so the product would use 1.5. Any model should get `num_ctx = 4096` as well, because the context takes memory.
