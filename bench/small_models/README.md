# Benchmark of small local models

Measures local models on the tasks of the background jobs (ADR 12), in Italian, English and mixed language, with
synthetic cases only. Results: [docs/research/small-local-models.md](../../docs/research/small-local-models.md).

```bash
python -m bench.small_models.run --media        # draws the images, records the speech (--tts "" to skip it)
python -m bench.small_models.run --model NAME --tasks facts,judge,entities,pages,scenes
python -m bench.small_models.run --whisper base --python /usr/bin/python3
python -m bench.small_models.rules              # the deterministic rules, for comparison
python -m bench.small_models.report             # aggregate tables
python -m bench.small_models.limits --model NAME --check bounded   # memory limits of ADR 13; also growth, reload, interrupt
```

- The model must be installed already: nothing is downloaded.
- Tasks for decision models: `gate`, `judge_decision`, `conflict_choice`, `conflict_steps`, `image_kind`.
- `extraction` runs the fact extraction step of Knowledge OS (#11).
- A model starts only when the resource check of ADR 13 allows it, and a question is interrupted when memory runs short.
- A model that grows by more than 1000 MB is unloaded, because llama-server caches old prompts.
- Rows are written after each case to `bench/results/`, which is not committed. A new run skips the finished ones.
- Speech uses Pocket TTS and ffmpeg if they are installed. They are not dependencies of the project.
