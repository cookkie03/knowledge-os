"""The dashboard's JSON API: which function answers which path.

server.py handles the HTTP side (checks, bodies, errors, static files, live
events); this module only maps a checked request to the view or action that
answers it. Every path a request names is matched against a fixed pattern
before any part of it is used.
"""

import re
from pathlib import Path

from .. import query_history, restore
from ..ingest import source_types
from . import actions, browse, jobs, remote_folders, review_api, sources, views

FACT_HISTORY = re.compile(r"^/api/facts/(\d{1,12})/history$")
FACT_ACTION = re.compile(r"^/api/facts/(\d{1,12})/([a-z]+)$")
JOB_ACTION = re.compile(r"^/api/jobs/([a-z]+)$")
JOB_CONTROL = re.compile(r"^/api/jobs/(\d{1,12})/(cancel|retry)$")
SOURCE_PATH = re.compile(r"^/api/sources/([a-z0-9_-]{1,40})(?:/(remove|secret|test))?$")
FOLDER_RULES = re.compile(r"^/api/sources/([a-z0-9_-]{1,40})/folder$")
FOLDER_STEP = re.compile(r"^/api/sources/([a-z0-9_-]{1,40})/folder/(plan|start|commit|stop)$")
FOLDER_FILE = re.compile(r"^/api/sources/([a-z0-9_-]{1,40})/folder/files/([0-9a-f]{64}\.[a-z0-9-]{1,10})$")
UPLOAD_PATH = re.compile(r"^/api/uploads/([a-z0-9_-]{1,40})$")
BACKUP_PATH = re.compile(r"^/api/backups/([A-Za-z0-9._-]{1,130})$")
REVIEW_PATH = re.compile(r"^/api/review/(\d{1,12})$")
REVIEW_ACTION = re.compile(r"^/api/review/(\d{1,12})/(accept|reject)$")
DOCUMENT_PATH = re.compile(r"^/api/documents/(\d{1,12})$")
LOG_PATH = re.compile(r"^/api/logs/([a-z-]+)$")


# First value of a query parameter, or `default`.
def param(query, name, default=None):
    values = query.get(name)
    return values[0] if values else default


# Answer a GET under /api/. `read(work)` runs work(db) on a read-only
# connection. Returns the JSON value; raises views.NotFound for an unknown path.
def api_get(server, path, query, read):
    config = server.config
    if path == "/api/overview":
        return read(lambda db: views.overview(config, db))
    if path == "/api/sources":
        return read(lambda db: views.sources(config, db))
    if FOLDER_RULES.match(path):
        return remote_folders.rules(config, FOLDER_RULES.match(path).group(1))
    if path == "/api/facts":
        status = param(query, "status")
        category = param(query, "category")
        limit = int(param(query, "limit", "100"))
        return read(lambda db: views.facts(db, status, category, limit, param(query, "text")))
    if FACT_HISTORY.match(path):
        fact_id = int(FACT_HISTORY.match(path).group(1))
        return read(lambda db: views.fact_history(db, fact_id))
    if path == "/api/duplicates":
        near = param(query, "near", "0") == "1"
        return read(lambda db: views.duplicates(config, db, near))
    if LOG_PATH.match(path):
        name = LOG_PATH.match(path).group(1)
        return views.logs(config, name, int(param(query, "lines", "200")))
    if path == "/api/review":
        return read(lambda db: review_api.queue_view(db, param(query, "status"), param(query, "limit")))
    if REVIEW_PATH.match(path):
        return read(lambda db: review_api.show_view(db, int(REVIEW_PATH.match(path).group(1))))
    if path == "/api/history":
        return query_history.read(config, problems_only=param(query, "problems") == "1")
    if path == "/api/embedding":
        return views.embedding_state(config)
    if path == "/api/search":
        return read(lambda db: browse.search_view(
            config, db, server.embedder, param(query, "q"), mode=param(query, "mode"),
            k=param(query, "k"), sources=query.get("source"), kinds=query.get("kind"),
            since=param(query, "since")))
    if path == "/api/documents":
        return read(lambda db: browse.document_list(
            db, sources=query.get("source"), kinds=query.get("kind"), title=param(query, "title"),
            since=param(query, "since"), sort=param(query, "sort"), offset=param(query, "offset"),
            limit=param(query, "limit")))
    if path == "/api/documents/facets":
        return read(browse.document_facets)
    if DOCUMENT_PATH.match(path):
        document_id = int(DOCUMENT_PATH.match(path).group(1))
        return read(lambda db: browse.document_view(
            db, document_id, param(query, "offset"), param(query, "max_chars")))
    if path == "/api/jobs":
        return read(lambda db: jobs.list_jobs(
            db, status=param(query, "status"), kind=param(query, "kind"), limit=param(query, "limit")))
    if path == "/api/source-types":
        # Uploaded exports land in this folder (sources.upload).
        return {"types": source_types.describe(), "upload_folder": str(Path(config["data_dir"]) / "imports")}
    if path == "/api/folders":
        return sources.folders(config, param(query, "path"))
    if path == "/api/rclone-remotes":
        return sources.rclone_remotes()
    if path == "/api/backups":
        return {"backups": restore.list_backups(config)}
    if BACKUP_PATH.match(path):
        return restore.backup_details(config, BACKUP_PATH.match(path).group(1))
    raise views.NotFound("not found")


# Largest JSON body accepted for a POST path, or None for the usual limit. A
# folder listing names every file, so it needs more.
def post_limit(path):
    step = FOLDER_STEP.match(path)
    if step and step.group(2) in ("plan", "commit"):
        return remote_folders.MAX_LISTING_BYTES
    return None


# Run a POST action. `body` is a JSON object. Returns the JSON result;
# raises views.NotFound for an unknown path.
def api_post(config, path, body):
    fact = FACT_ACTION.match(path)
    job = JOB_ACTION.match(path)
    control = JOB_CONTROL.match(path)
    source = SOURCE_PATH.match(path)
    folder = FOLDER_STEP.match(path)
    if folder:
        return remote_folders.post(config, folder.group(1), folder.group(2), body)
    if fact:
        return actions.fact_action(config, int(fact.group(1)), fact.group(2), body)
    if job:
        return jobs.start(config, job.group(1), body)
    if control and control.group(2) == "cancel":
        job_id = int(control.group(1))
        return remote_folders.cancel(config, job_id) or jobs.cancel(config, job_id)
    if control:
        return jobs.retry(config, int(control.group(1)))
    review_decision = REVIEW_ACTION.match(path)
    if review_decision:
        return review_api.review_action(config, int(review_decision.group(1)), review_decision.group(2), body)
    if path == "/api/sources":
        return sources.create(config, body)
    if path == "/api/history/delete":
        return delete_history(config, body)
    if source:
        name, action = source.groups()
        if action is None:
            return sources.update(config, name, body)
        if action == "remove":
            return sources.remove(config, name, body)
        if action == "secret":
            return sources.set_secret(config, name, body)
        return sources.test_connection(config, name)
    raise views.NotFound("not found")


# Delete the query history (ADR 14). The page asks the owner to type
# "delete"; the request must carry it. The audit log records the count only.
def delete_history(config, body):
    if body.get("confirm") != "delete":
        raise ValueError('type "delete" to confirm')
    count = query_history.delete(config)
    jobs.record(config, f"query history deleted ({count} entries)")
    return {"deleted": count}
