"""The kos commands that work on an open runtime, plus the server, hook and client-install commands."""

import sys
from pathlib import Path

from .. import backups, dreaming, maintenance, memory, query_history, restore
from ..agents import hooks, integrations
from ..ingest import pipeline
from ..ingest.sources import SESSION_TYPES
from ..store import documents, jobs, runs
from ..text import preview
from .output import log, print_json


# Run an ingest pass over the configured sources.
def cmd_ingest(args, runtime):
    results = pipeline.run(
        runtime["db"], runtime["embedder"], runtime["config"], names=args.sources or None, log=log,
        force=args.force, allow_mass_delete=args.allow_mass_delete, limit=args.limit, progress=_progress(args),
        background=runtime["background"],
    )
    if args.json:
        print_json(results)
    _summary(args, _results_summary(results))
    return _exit_status(results)


# One line per source for the job summary: what changed, or the error.
def _results_summary(results):
    parts = []
    for name, stats in results.items():
        if "error" in stats:
            parts.append(f"{name}: failed: {stats['error']}")
        elif "skipped" in stats:
            parts.append(f"{name}: skipped: {stats['skipped']}")
        else:
            parts.append(f"{name}: {stats['added']} added, {stats['updated']} updated, {stats['deleted']} deleted")
    return "; ".join(parts) or "no sources"


# Set the summary of the job this command runs as, if any.
def _summary(args, text):
    job = getattr(args, "job", None)
    if job is not None:
        job.summary = text


# The progress callback of the job this command runs as (ADR 7), if any.
def _progress(args):
    job = getattr(args, "job", None)
    return job.progress if job is not None else None


# Exit status of an ingest or capture: 1 when any source failed, so systemd
# timers and scripts see the failure.
def _exit_status(results):
    for stats in results.values():
        if "error" in stats:
            return 1
    return 0


# Index agent sessions without taking the ingest lock. With items: just those
# transcript paths or session URIs; without: every new or changed session of
# every session source (what the capture timer runs).
def cmd_capture(args, runtime):
    config = runtime["config"]
    names = list(args.source or [])
    if not names:
        for source in config["sources"]:
            if source["type"] in SESSION_TYPES and source.get("enabled", True):
                names.append(source["name"])
    if not names:
        log("capture: no session sources configured")
        return 0
    results = pipeline.run(runtime["db"], runtime["embedder"], config, names=names, log=log,
                         targeted=True, only=args.items or None, progress=_progress(args),
                         background=runtime["background"])
    _summary(args, _results_summary(results))
    log(f"capture {' '.join(args.items) or 'all sessions'}: {results}")
    return _exit_status(results)


# Print database and source status.
def cmd_status(args, runtime):
    summary = runs.source_summary(runtime["db"])
    totals = runs.totals(runtime["db"])
    running = jobs.list_jobs(runtime["db"], status="running")
    if args.json:
        print_json({"totals": totals, "sources": summary, "running_jobs": running})
        return 0
    print(f"{totals['documents']} documents, {totals['chunks']} chunks ({totals['chunk_links']} links), {totals['live_facts']} live facts")
    configured = []
    for source in runtime["config"]["sources"]:
        configured.append(source["name"])
    names = sorted(set(configured) | set(summary))
    for name in names:
        entry = summary.get(name, {"documents": 0, "chunks": 0, "last_run": None, "state": "never run"})
        run = entry.get("last_run") or {}
        state = entry["state"]
        when = (run.get("finished_at") or run.get("started_at") or "")[:19]
        error = f"  error: {run['error']}" if run.get("error") else ""
        marker = "" if name in configured else "  (not in config)"
        print(f"  {name:18} {entry['documents']:7} docs {entry['chunks']:8} chunks  {state} {when}{error}{marker}")
    for job in running:
        count = f" {job['done']}/{job['total']}" if job["total"] else ""
        print(f"job #{job['id']} {job['kind']}: {job['stage'] or 'starting'}{count}")
    return 0


# Print search hits in ranked order.
def _print_hits(hits):
    for rank, hit in enumerate(hits, start=1):
        origin = hit["sources"][0]
        date = (origin.get("date") or "")[:10]
        more = f" (+{len(hit['sources']) - 1} more sources)" if len(hit["sources"]) > 1 else ""
        print(f"{rank}. [{hit['score']:.3f}] {origin['source']}: {origin['title']} {date} (doc {origin['document_id']}){more}")
        print("   " + preview(hit["text"], 300))


# Search the knowledge base.
def cmd_search(args, runtime):
    hits = query_history.search_and_record("cli", runtime["db"], runtime["embedder"], runtime["config"], args.query,
                                           k=args.k, sources=args.source, kinds=args.kind, since=args.since,
                                           mode="keyword" if args.keyword else "semantic", context=args.context)
    facts = [] if args.keyword else memory.recall(runtime["db"], runtime["embedder"], args.query, k=3,
                                                   min_score=runtime["config"]["hooks"]["min_score"])
    if args.json:
        print_json({"facts": facts, "hits": hits})
        return 0
    for fact in facts:
        print(f"* fact #{fact['id']} [{fact['status']}] {preview(fact['text'], 200)}")
        _print_conflicts(fact)
    if not hits:
        print("no results")
    _print_hits(hits)
    return 0


# Print one document by id.
def cmd_show(args, runtime):
    document = documents.get_document(runtime["db"], args.document_id)
    if document is None:
        print(f"document {args.document_id} does not exist", file=sys.stderr)
        return 1
    if args.json:
        print_json(document)
        return 0
    print(f"# {document['title']}\n{document['source']} | {document['uri']} | {document['kind']} | {document['updated_at'] or ''}\n")
    print(document["text"])
    return 0


# Store a durable fact.
def cmd_remember(args, runtime):
    result = memory.remember(runtime["db"], runtime["embedder"], runtime["config"], args.text,
                             category=args.category, scope=args.scope, origin="user",
                             status="candidate" if args.candidate else "active")
    if args.json:
        print_json(result)
        return 0
    fact = result["fact"]
    print(f"{result['action']} fact #{fact['id']} [{fact['status']}]")
    for similar in result["similar"]:
        print(f"  similar: #{similar['id']} ({similar['score']}) {preview(similar['text'], 120)}")
    for replaced in result["replaced"]:
        print(f"  replaced: #{replaced['id']} {preview(replaced['text'], 120)}")
    _print_conflicts(fact)
    return 0


# Below a contested fact, show what contradicts it and the review to run.
def _print_conflicts(fact):
    for conflict in fact["conflicts"]:
        other = conflict["fact"]
        since = f", valid from {other['valid_from']}" if other["valid_from"] else ""
        print(f"  ! {conflict['kind']} with #{other['id']} [{other['status']}] {preview(other['text'], 160)} "
              f"(from {other['origin']}, recorded {other['created_at'][:10]}{since}; "
              f"see `kos review show {conflict['proposal']}`)")


# Recall facts matching a query.
def cmd_recall(args, runtime):
    facts = memory.recall(runtime["db"], runtime["embedder"], args.query, k=args.k, scope=args.scope)
    if args.json:
        print_json(facts)
        return 0
    for fact in facts:
        print(f"#{fact['id']} [{fact['status']}] ({fact['score']}) {fact['text']}")
        _print_conflicts(fact)
    return 0


# List or modify stored facts.
def cmd_facts(args, runtime):
    db = runtime["db"]
    if args.at is not None and args.action != "list":
        print("--at works only with `kos facts list`", file=sys.stderr)
        return 2
    if args.action == "list":
        if args.at is not None:
            facts = memory.believed_on(db, args.at, status=args.status, category=args.category, limit=args.limit)
        else:
            facts = memory.list_facts(db, status=args.status, category=args.category, limit=args.limit)
        if args.json:
            print_json(facts)
        else:
            for fact in facts:
                print(f"#{fact['id']} [{fact['status']}] {fact['category']} ({fact['scope']}) {preview(fact['text'], 160)}")
        return 0
    if args.fact_id is None:
        print("this action needs a fact id", file=sys.stderr)
        return 2
    if args.action == "confirm":
        result = memory.confirm(db, args.fact_id)
    elif args.action == "retire":
        result = memory.retire(db, args.fact_id, reason=args.text or "")
    elif args.action == "supersede":
        if not args.text:
            print("supersede needs the replacement text", file=sys.stderr)
            return 2
        result = memory.supersede(db, runtime["embedder"], runtime["config"], args.fact_id, args.text)
    else:
        result = memory.history(db, args.fact_id)
    print_json(result)
    return 0


# Run one dreaming cycle.
def cmd_dream(args, runtime):
    settings = runtime["config"]["llm"]

    # Asked before every question to the local model (ADR 13).
    def may_continue():
        return runtime["background"].may_continue(settings["model"], settings["url"])

    report = dreaming.dream(runtime["db"], runtime["config"], runtime["embedder"].dimensions,
                            progress=_progress(args), may_continue=may_continue,
                            watch=runtime["background"].watch)
    print_json(report)
    _summary(args, f"{len(report['promoted'])} promoted, {len(report['superseded'])} superseded, "
                   f"{len(report['review'])} to review, model {report['model']['status']}")
    return 0


# Report duplicate documents and chunks.
def cmd_duplicates(args, runtime):
    report = maintenance.duplicates(runtime["db"], runtime["config"], runtime["embedder"].dimensions,
                                    near=args.near, threshold=args.threshold, limit=args.limit)
    if args.json:
        print_json(report)
        return 0
    print(f"identical documents: {len(report['identical_documents'])} groups")
    for group in report["identical_documents"]:
        names = []
        for document in group["documents"]:
            names.append(f"{document['source']}: {document['title']}")
        print("  - " + " | ".join(names))
    print(f"chunks shared by several documents: {len(report['shared_chunks'])} (showing top)")
    for shared in report["shared_chunks"][:10]:
        print(f"  - {len(shared['documents'])} documents: {preview(shared['text'], 100)}")
    if args.near:
        print(f"near-duplicate chunk pairs (>= {args.threshold}): {len(report['near_duplicates'])}")
        for pair in report["near_duplicates"][:20]:
            print(f"  - {pair['score']}: {pair['documents'][0][:1]} ~ {pair['documents'][1][:1]}")
    return 0


# Create a database backup, then copy it to `backup.target` when one is set. A
# failed copy fails the command, but the local backup stays.
def cmd_backup(args, runtime):
    path = maintenance.backup(runtime["db"], runtime["config"], keep=args.keep)
    print(path)
    _summary(args, f"wrote {Path(path).name}")
    copy = backups.copy_to_target(runtime["config"], path, keep=args.keep)
    if copy is not None:
        print(copy)
        _summary(args, f"wrote {Path(path).name}, copied to the backup target")
    return 0


# Restore a backup (ADR 8). Without --yes, show the backup next to the live
# database and change nothing.
def cmd_restore(args, runtime):
    config = runtime["config"]
    if not args.yes:
        details = restore.backup_details(config, args.backup)
        live = runs.totals(runtime["db"])
        print(f"backup {details['name']}: {details['totals']['documents']} documents, "
              f"{details['totals']['live_facts']} facts")
        print(f"live database: {live['documents']} documents, {live['live_facts']} facts")
        print("Everything indexed or remembered since the backup will be gone (a safety copy is taken first).")
        print(f"Run `kos restore {args.backup} --yes` to restore.")
        return 0
    result = restore.restore(runtime["db"], config, args.backup, log=log)
    print_json(result)
    _summary(args, f"restored {result['restored']}; safety copy {result['safety_backup']}")
    return 0


# Re-embed all chunks and facts.
def cmd_reindex(args, runtime):
    result = maintenance.reindex(runtime["db"], runtime["embedder"], runtime["config"], log=log,
                                 progress=_progress(args))
    print_json(result)
    _summary(args, f"re-embedded {result['chunks']} chunks and {result['facts']} facts")
    return 0


# Start the MCP server.
def cmd_mcp(args):
    from ..agents.mcp_server import serve

    serve(transport=args.transport, host=args.host, port=args.port, path=args.path)
    return 0


# Run the browser dashboard until interrupted. It loads its own configuration
# and opens read-only connections per request, so it gets no shared runtime.
def cmd_dashboard(args):
    from ..config import load_config
    from ..dashboard.server import serve

    serve(load_config(), host=args.host, port=args.port)
    return 0


# Run a lifecycle hook event.
def cmd_hook(args):
    return hooks.run_hook(args.event)


# Install client integration and hooks.
def cmd_install(args):
    result = integrations.install(args.client, dry_run=args.dry_run, hooks=not args.no_hooks, context=args.context)
    print_json(result)
    return 0


# Remove client integration and hooks.
def cmd_uninstall(args):
    print_json(integrations.uninstall(args.client, dry_run=args.dry_run))
    return 0
