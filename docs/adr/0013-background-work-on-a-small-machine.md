# 13. Background work waits for room and always finishes

Date: 2026-12-22
Status: Accepted by the owner in outline (issue #18); the configuration keys in point 6 are proposed with the change.

## Context

Knowledge OS runs on small machines shared with other programs: 13 GiB of RAM
or less, no GPU, swap often in use. Two kinds of work compete there. A search
must answer in about a second. Ingest, capture, re-indexing and the nightly
model questions may take all night, but must finish without exhausting memory or
running the processor flat out for hours. Until now each of them started at
once, sent large batches to Ollama and could load a second model next to the
first. ADR 12 asks for a resource check before the local model and left it open.

## Decision

1. **One mechanism, `background.py`.** Work is cut into short units, seconds
   to minutes long, and each one passes the same check before it starts:
   - no memory pressure (`/proc/pressure/memory`) above a limit;
   - no search in the last 10 seconds; a unit gives way for at most 2 minutes,
     so constant use slows a job but cannot stop it;
   - no other Knowledge OS process is using a model;
   - available memory (`/proc/meminfo`) covers a reserve plus the model, when
     the model is not loaded yet, and what the next questions may add (point 9).
2. **Wait, do not fail.** Without room the job looks again after 2, 4, 8... up
   to 60 seconds, for as long as it takes. Only real errors end it. The one
   exception is a capture started by a session-end hook: there is one process
   per session, so after 10 minutes it leaves the session to the capture timer
   and ends as `cancelled` with the reason.
3. **One heavy model at a time.** Background jobs take turns through a lock
   file in the data directory, which the kernel releases however the process
   dies. Before loading a model, the job asks Ollama to unload the other
   configured one. Models of other programs are never touched. Searches never
   take the lock and never wait: one may load the embedding model beside the
   local model, and it is unloaded again before the next question.
4. **Rest.** After each unit the job sleeps for a share of the time the unit
   took. This bounds the average load, and so heat and power. No temperature
   is read: sensors differ too much between machines.
5. **Checkpoints.** Any unit can be the last one before a kill:
   - ingest commits document by document; a long document also saves its
     embedded chunks every 32, and the next run finds them by hash. They have no
     document until it is complete, so unused chunks are collected only at the
     end of a full run in which embedding never failed;
   - re-indexing saves its position in `meta.reindex_checkpoint` with each
     batch, and starts over if the index or the model changed meanwhile;
   - the model step of a dream saves its position with each answer (ADR 12).
6. **Settings**, in `[background]`: `min_available_mb` (1000),
   `max_memory_pressure` (20, percent of the last 10 seconds) and `rest` (0.5).
7. **Visible waiting, no schema change.** A waiting job stays `running` with
   the stage `waiting: <reason>` (ADR 7). `kos status` and the dashboard show it.
8. **systemd limits are the second line of defence.** `MemoryHigh`, which slows
   a process, is always below `MemoryMax`, which kills it. The measured nightly
   peak is about 1.4 GB, file cache included; the limits are 2G and 3G, with one
   core of CPU. After an out-of-memory kill the sync unit still goes on to the
   dream. The backup has a unit and timer of its own (issue #29), so a sync
   that waits for memory never holds it up. The MCP server has only a `MemoryMax`, because it
   answers searches. Ollama is another service, with limits of its own.
9. **The prompt cache is bounded by unloading** (added 2026-12-23). A model
   grows while it answers, see below. Therefore a session of questions:
   - reserves 125 MB for each question, and room for 8 of them before it loads
     the model;
   - unloads the model after 8 questions, or earlier when the next one does not
     fit. The next question loads it again with an empty cache. A model found
     already loaded has a cache of unknown size, so it is unloaded first;
   - watches memory twice a second during each question. Under 70% of
     `min_available_mb`, or after 10 seconds above 1.5 times
     `max_memory_pressure`, it closes the connection, which makes Ollama stop.
     The model step ends, the model is unloaded, and the item, which has no
     checkpoint yet, is asked again the next night.

## Why a model grows

Checked in the source of Ollama 0.40.12 and of the llama.cpp release it
contains (b11901), and in the log of the Ollama service on the target machine.

Confirmed:

- Ollama runs `llama-server`, which copies the state of the previous prompt to
  main memory when an unrelated one arrives. The limit is 8192 MiB by default
  (`--cache-ram`), and Ollama changes it only for decision models.
- No request can limit it: Ollama always sends `cache_prompt: true` and has no
  option for the cache. Unloading the model ends the process and frees it.
- The log reports 100 to 110 MiB for each prompt of the 4B model, and at most
  5.1 GB in total. `/api/ps` does not show this growth.
- Before the reboot of 22 December the cache held 29 prompts, 3.0 GB, about a
  minute before the log ends. `systemd-oomd` was looking for something to stop.

- With `lfm3:1.7b` on Ollama 0.40.25 a question adds 6.4 MB. Point 9 was tried with
  that model: see [small-local-models.md](../research/small-local-models.md).

Inferred:

- That this growth caused the reboot. It took the memory that was missing, but
  the log ends without naming a cause, and other programs were running too.
- That `LLAMA_ARG_CACHE_RAM=0` in the environment of the Ollama service turns
  the cache off. `llama-server` reads that variable and Ollama passes its own
  environment on, but it was not tried. It would affect every program that uses
  Ollama, so it is a choice of the owner and nothing here depends on it.
- That 125 MB is enough for other models and longer prompts. When it is not, the
  check before each question and the watch during it still apply.

## Interface

```python
background = Background(config, report=job.waiting, max_wait=None)

# One unit that uses a model. Waits, reserves the model, runs, releases, rests.
# Raises Postponed after max_wait seconds without room; None waits forever.
with background.step(model, url):
    ...

# Before heavy work that loads no model. Same waiting, nothing is reserved.
background.wait_for_room()

# A session of many calls to one model: ask before each call.
reason = background.may_continue(model, url)   # "" to go on, or why to stop
with background.watch(provider.cancel) as watch:  # stops a question midway
    ...                                        # then watch.reason says why
background.close()                             # releases the model
```

- `kos ingest`, `capture`, `reindex` and `dream` find a ready one in
  `runtime["background"]`, already connected to their job.
- An embedder whose `background` attribute is set uses `step` by itself for
  documents, in requests of at most 2 texts so a search waits little.
- `may_continue` waits up to 10 minutes before answering with a reason. The
  model stays reserved between calls, so models are not swapped back and forth.
- Never call any of these inside a database transaction: they sleep.
- Save the result of a unit before asking for the next one.

`nightshift.Shift` (ADR 12) stays as a thin layer above `may_continue`. It owns
what belongs to a night, the time budget and what to do when the provider fails,
and contains no resource check: it only connects `watch` to the provider's
`cancel`. A `ShiftOver` stops the model step, not the cycle.

## Consequences

- Background work is slower on purpose: resting alone adds half of the working
  time by default. `rest = 0` removes it.
- On a machine that never has room, a nightly job waits for days. The job says
  so, and Cancel stops it. Backups go on every night all the same.
- Loading the model again every 8 questions takes time, which counts against the
  time budget of the night. How much was not measured.
- An item whose question always runs out of memory is tried again every night and
  holds back those after it. The dream report says so; a smaller model, or a lower
  `num_ctx`, solves it.
- The checks are estimates: another program can take the memory right after
  one. Small units, the systemd limits and the checkpoints cover that case.
- Without `/proc` (macOS) the memory checks are skipped; turns, priority to
  searches and rest still apply.
