# Capturing transcripts through an API proxy

Status: research note, December 2026. Input for issue #21. It changes no
decision and no code.

**Recommendation: do not build a proxy.** OmniRoute, the gateway named in the
issue, already records request and response bodies and can export them. If an
agent ever appears that only a gateway can capture, read OmniRoute's records with
a small source adapter. No such agent is known today.

## How this was checked

By reading the source of the installed OmniRoute, version 3.8.54 (MIT licence).
Its settings, stored logs and keys were not opened, no request was sent through it
and nothing was changed. What follows is what the code does, not a test of it.
Text marked **Analysis** is reasoning or arithmetic on invented sizes.

## What OmniRoute offers

| Mechanism | Has the conversation? | Notes |
|---|---|---|
| Webhooks (`request.completed`, ...) | No | The documented payload is model, provider, latency and token counts |
| Plugins | Only without streaming | `onRequest` gets the request. For a streamed answer `onResponse` gets `{streamed: true}` and `onStreamComplete` gets usage and timing, not text |
| Call logs | Yes | One JSON file per request, `call_logs/<date>/<time>_<id>.json`, with `requestBody` and `responseBody` |
| Log export | Yes, when turned on | A job, hourly by default, sends new call logs to a destination: BigQuery or OTLP over HTTP |

**Call logs**
- A file is limited to 512 KB, or to a separate configurable limit when detailed
  pipeline capture is on. Bodies over the limit are replaced by a marker.
- Files are readable by their owner only.
- Each row can hold the client's own session id. The code names OpenCode, Claude
  Code and Codex as clients that send one.
- For streams, a collector builds a summary from every event, including those it
  does not keep.

**Log export**
- Bodies are off by default (`include_bodies`). They are cut at 256 KB by default.
- A saved position means a failed batch is sent again later.
- Bodies pass through OmniRoute's own redaction, and requests made with a
  "no log" key carry none.
- The exported record has OmniRoute's session tag, not the client's session id.
- Knowledge OS has no OTLP receiver, so this route needs a new service.

## Against the issue's requirements

| Requirement | Own proxy | OmniRoute's records |
|---|---|---|
| Reuse before building | No | Yes |
| Streaming answers reassembled | To write, for each API format | Done by OmniRoute |
| Never break the upstream call | A new point of failure for every request | Recorded beside the request; Knowledge OS only reads afterwards |
| Local spool | To write | The call log files |
| Secret scrubber before storage | Yes, in Knowledge OS | Yes, in Knowledge OS: the ingest pipeline scrubs every source |

## Why it is not worth doing now

**Little is left to capture.** Claude Code and Codex are saved by hooks and the
capture timer, OpenCode by the timer, and any agent that writes its conversations
to a file can use the `jsonl` source. The web apps do not go through a gateway,
as the issue says; they are covered by their exports.

**A gateway sees requests, not conversations** (**Analysis**). Chat APIs are
usually stateless, so each call repeats everything said so far. With an invented
session of 20 KB of instructions and tools plus 8 KB added by each call:

| Calls | Distinct text | Total recorded | Calls over 256 KB | Calls over 512 KB |
|---:|---:|---:|---:|---:|
| 10 | 100 KB | 640 KB | 0 | 0 |
| 50 | 420 KB | 11,200 KB | 21 | 0 |
| 100 | 820 KB | 42,400 KB | 71 | 39 |

An adapter would have to:

- group calls into sessions, and keep only the last complete call of each;
- recognise conversations that were compacted, branched or retried;
- drop system prompts, tool calls, sub-agents and requests made by programs;
- skip agents already captured by their own source, or index them twice.

The size limits hurt most in long sessions. A log over its limit loses the
request body first, and an export cut at 256 KB keeps the start of the request, while the
newest messages are at the end.

**It widens what is stored.** Every program using the gateway would be recorded,
not only the chosen agents.

## If a client needs it later

1. Confirm that it writes no transcript of its own and sends a session id.
2. Add a source type that reads the call log files, read-only, for named clients
   only. It works like the other session sources: one document per session, from
   its last complete call, through the same scrubber.
3. Before that, measure on synthetic requests how often the size limit is hit and
   whether streamed answers are complete. This needs a test instance of OmniRoute,
   and was not done here.

This needs no proxy, no new service and no `POST /capture` endpoint.
