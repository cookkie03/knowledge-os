"""Dreaming: the nightly consolidation of facts (ADR 11).

One cycle has three deterministic steps:

1. candidates with enough independent evidence become active;
2. every fact that changed since the last cycle is compared with the live
   facts, and each conflict becomes a proposal, or is settled by the automatic
   rule;
3. open conflicts are looked at again, because a start date in the future may
   have arrived.

With `[memory] learn_from_sessions`, a fourth one proposes facts from the user's
words in new sessions (retain.py).

Then, only when the configuration turns it on, the local model classifies
conflicts (classifier.py) and proposes facts from new transcripts
(extraction.py), in this order (ADR 12). It can neither fail the cycle nor change a
fact.

The cycle is incremental and resumable. `fact_events` ids only grow, so the
checkpoint in ``meta`` is the last event taken into account. It moves in the same
transaction as the results of each fact: an interrupted cycle neither repeats
nor loses work. Proposals are unique per pair, so even a repeated comparison
changes nothing.

Every cycle writes a report to ``<data_dir>/dreams/``, also when it fails.
"""

import datetime
import json
import os
import tempfile
import time
from pathlib import Path

from . import classifier, extraction, llm, resolution, retain
from .nightshift import Shift
from .shared_files import share
from .store import facts, proposals
from .store.db import get_meta, run_in_transaction, set_meta
from .text import now_iso

# Version of the whole process, recorded in every report.
PROCESS = "dream-1"
CHECKPOINT = "dream_fact_event"
KEEP_REPORTS = 90


# Write a report atomically, replacing the one written when the cycle began.
def _write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, partial = tempfile.mkstemp(dir=path.parent, prefix=".dream-", suffix=".partial")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, ensure_ascii=False)
        share(partial)
        os.replace(partial, path)
    except BaseException:
        os.unlink(partial)
        raise


# Delete the oldest reports beyond KEEP_REPORTS. Decisions are not lost with
# them: those live in `proposals` and `fact_events`.
def _prune_reports(folder):
    for old in sorted(folder.glob("dream-*.json"))[:-KEEP_REPORTS]:
        old.unlink(missing_ok=True)


# Run one cycle and return its report. `progress(stage, done, total)`, when
# given, hears about each fact (ADR 7). `may_continue()` checks the machine's
# resources before every question to the local model, and returns "" or a
# reason to stop; without it no model is ever used. `watch(stop)` watches
# memory during a question (see nightshift.Shift). `model` replaces the
# configured provider in tests.
def dream(db, config, dimensions, progress=None, may_continue=None, model=None, watch=None):
    started = time.monotonic()
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d-%H%M%S-%f")
    path = Path(config["data_dir"]) / "dreams" / f"dream-{stamp}.json"
    checkpoint = _checkpoint(db)
    report = {
        "process": PROCESS, "rules": resolution.RULES, "status": "running", "started_at": now_iso(),
        "finished_at": None, "seconds": None, "checkpoint": {"from": checkpoint, "to": checkpoint},
        "facts_examined": [], "promoted": [], "proposed": [], "superseded": [], "review": [], "learned": {},
        "model": {"status": "off"}, "error": "",
    }
    _write_report(path, report)
    try:
        run_in_transaction(db, _promote, int(config["memory"]["promote_evidence"]), report)
        _compare_changed(db, config, dimensions, report, progress)
        _reconsider_open(db, report)
        report["learned"] = _learn(db, config, progress)
        report["model"] = _model_step(db, config, dimensions, progress, may_continue, model, watch)
        report["review"] = _review_list(db)
        report["status"] = "ok"
    except BaseException as error:
        report["status"] = "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
        report["error"] = str(error) or type(error).__name__
        raise
    finally:
        report["checkpoint"]["to"] = _checkpoint(db)
        report["finished_at"] = now_iso()
        report["seconds"] = round(time.monotonic() - started, 3)
        _write_report(path, report)
        _prune_reports(path.parent)
    return report


# The last fact event taken into account.
def _checkpoint(db):
    return int(get_meta(db, CHECKPOINT, "0"))


# Step 1: promote candidates with enough independent evidence.
def _promote(db, promote_at, report):
    rows = db.execute("SELECT * FROM facts WHERE status = 'candidate' AND evidence >= ?", (promote_at,)).fetchall()
    for row in rows:
        db.execute("UPDATE facts SET status = 'active', updated_at = ? WHERE id = ?", (now_iso(), row["id"]))
        facts.event(db, row["id"], "promoted", f"evidence {row['evidence']} >= {promote_at}")
        report["promoted"].append(row["id"])


# Step 2: compare every fact with events after the checkpoint, in the order of
# its last event, one transaction per fact.
def _compare_changed(db, config, dimensions, report, progress):
    threshold = float(config["memory"]["near_duplicate"])
    changed = db.execute(
        "SELECT fact_id, MAX(id) AS last_event FROM fact_events WHERE id > ? GROUP BY fact_id ORDER BY last_event",
        (_checkpoint(db),),
    ).fetchall()

    # Results of one fact and the new checkpoint, committed together. The
    # checkpoint never moves back, even if two cycles run at the same time.
    def work(db, fact_id, last_event):
        outcome = resolution.detect(db, fact_id, threshold, dimensions)
        set_meta(db, CHECKPOINT, max(last_event, _checkpoint(db)))
        return outcome

    for index, row in enumerate(changed):
        outcome = run_in_transaction(db, work, row["fact_id"], row["last_event"])
        report["facts_examined"].append(row["fact_id"])
        report["proposed"].extend(outcome["proposed"])
        report["superseded"].extend(outcome["replaced"])
        if progress is not None:
            progress("comparing facts", index + 1, len(changed))


# Step 3: apply the automatic rule to open conflicts for which it now holds.
def _reconsider_open(db, report):
    for proposal in proposals.select(db):
        replaced = run_in_transaction(db, resolution.reconsider, proposal["id"])
        if replaced is not None:
            report["superseded"].append(replaced)


# Step 4, when it is turned on: propose facts from new sessions, by rules. It
# comes before the model, whose night may end early.
def _learn(db, config, progress):
    if not config["memory"]["learn_from_sessions"]:
        retain.skip(db)
        return {"status": "off"}
    if progress is not None:
        progress("reading new sessions", 0, 0)
    return dict(retain.run(db), status="ok")


# The optional model step. Whatever goes wrong with the model is written in
# the report, and the results of the deterministic steps stand.
def _model_step(db, config, dimensions, progress, may_continue, model, watch):
    conflicts_on = llm.enabled(config, "conflicts")
    facts_on = llm.enabled(config, "facts")
    if not conflicts_on:
        classifier.skip(db)
    if not facts_on:
        retain.skip(db, extraction.POSITION)
    if not conflicts_on and not facts_on:
        return {"status": "off"}
    if may_continue is None:
        return {"status": "skipped", "reason": "no check of the machine's memory is available"}
    settings = config["llm"]
    shift = Shift(model or llm.make_model(config), may_continue, settings["budget_minutes"] * 60, settings["timeout"],
                  watch=watch)
    result = {"status": "ok", "name": shift.model.name, "calls": 0}
    try:
        if conflicts_on:
            if progress is not None:
                progress("classifying conflicts", 0, 0)
            result["conflicts"] = classifier.run(db, config, dimensions, shift)
            result["conflicts"]["process"] = classifier.PROCESS
        if facts_on:
            if progress is not None:
                progress("reading new transcripts", 0, 0)
            result["facts"] = extraction.run(db, shift)
            result["facts"]["process"] = extraction.PROCESS
    finally:
        shift.close()
    result["calls"] = shift.calls
    for task in ("conflicts", "facts"):
        if result.get(task, {}).get("stopped"):
            result["status"] = "stopped"
    return result


# Everything waiting for a decision, in the form `kos dream` has always
# printed ("facts", "score", "reason"), plus the proposal to decide on.
def _review_list(db):
    entries = []
    for proposal in proposals.select(db):
        about = [fact_id for fact_id in (proposal["other_id"], proposal["fact_id"]) if fact_id is not None]
        entries.append({
            "facts": about, "score": proposal["score"],
            "reason": proposal["reason"], "kind": proposal["kind"], "proposal": proposal["id"],
        })
    return entries
