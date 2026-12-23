"""`kos pages`: the knowledge page of the user or of a project (ADR 22)."""

import sys

from .. import pages
from ..text import preview
from .output import print_json

# How the state of a source is told to a person; a current one needs no words.
STATES = {"changed": " [the document no longer says this]", "gone": " [document no longer indexed]"}


# One fact with its dates, the facts against it and its sources.
def _print_fact(fact):
    period = ""
    if fact["valid_from"] or fact["valid_to"]:
        period = f" (valid {fact['valid_from'] or '?'} to {fact['valid_to'] or 'now'})"
    print(f"- #{fact['id']} {fact['text']}{period}")
    for conflict in fact["conflicts"]:
        print(f"    against #{conflict['fact']['id']} {conflict['fact']['text']} (proposal {conflict['proposal']})")
    for source in fact["sources"]:
        print(f"    \"{preview(source['quote'], 200)}\"")
        print(f"      {source['source']}: {source['title']}, {(source['date'] or '')[:10]}{STATES.get(source['state'], '')}")
    if not fact["sources"]:
        print("    no recorded source")


# A titled group of facts; nothing when it is empty.
def _print_group(title, facts):
    if facts:
        print(f"\n## {title}")
        for fact in facts:
            _print_fact(fact)


# One line per change, with what replaced or contradicts the fact.
def _print_changes(changes, since):
    print(f"\n## Changes after {since}")
    for change in changes:
        line = f"- {change['at'][:10]} {change['change']}: #{change['fact_id']} {preview(change['text'], 160)}"
        if change["change"] == "dated":
            line += f" (valid {change['valid_from'] or '?'} to {change['valid_to'] or 'now'})"
        elif change["change"] == "source added":
            line += f" (from {change['title']})"
        elif change.get("other_id"):
            line += f" / #{change['other_id']} {preview(change['other_text'], 160)}"
        print(line)
    if not changes:
        print("nothing")


# Print a page for a person to read.
def _print_page(page, since):
    day = f", as known at the end of {page['at']}" if page["at"] else ""
    print(f"# {page['scope']}{day}")
    print(f"last change: {page['last_change'] or 'none'}")
    for section in page["sections"]:
        _print_group(section["category"], section["facts"])
    _print_group("contested (decide with `kos review`)", page["contested"])
    _print_group("not confirmed", page["candidates"])
    _print_group("not in force on this day", page["not_in_force"])
    if since is not None:
        _print_changes(page["changes"], since)


# List the pages, or show one.
def cmd_pages(args, runtime):
    db = runtime["db"]
    if args.scope is None:
        if args.since is not None:
            print("--since needs the scope of a page", file=sys.stderr)
            return 2
        found = pages.list_pages(db, args.at)
        if args.json:
            print_json(found)
            return 0
        for entry in found:
            print(f"{entry['facts']:5}  {entry['scope']}")
        if not found:
            print("no facts yet")
        return 0
    page = pages.build(db, args.scope, at=args.at, since=args.since)
    if args.json:
        print_json(page)
    else:
        _print_page(page, args.since)
    return 0
