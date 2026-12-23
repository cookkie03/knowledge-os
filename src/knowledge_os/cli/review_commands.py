"""`kos review`: list proposals and decide on them (ADR 11)."""

import sys

from .. import review
from ..text import preview
from .output import print_json


# One line per fact of a proposal.
def _print_fact(label, fact):
    if fact is None:
        return
    period = ""
    if fact["valid_from"] or fact["valid_to"]:
        period = f", valid {fact['valid_from'] or '?'} to {fact['valid_to'] or 'now'}"
    print(f"  {label} #{fact['id']} [{fact['status']}] {preview(fact['text'], 200)}")
    print(f"        from {fact['origin']}, recorded {fact['created_at'][:10]}{period}, scope {fact['scope']}")


# A proposed fact, with the words it comes from and where they are.
def _print_new_fact(proposal):
    category = proposal["payload"].get("category", "general")
    print(f"  proposed ({category}): {proposal['payload']['text']}")
    if proposal["payload"].get("project"):
        print(f"  project of the session: {proposal['payload']['project']}")
    for entry in proposal["evidence"]:
        print(f"  \"{preview(entry['quote'], 200)}\"")
        print(f"        {entry['source']}: {entry['title']}, {(entry['date'] or '')[:10]} "
              f"(`kos show {entry['document_id']}`)")


# Print one proposal for a person to read.
def _print_proposal(proposal):
    print(f"proposal {proposal['id']} [{proposal['status']}] {proposal['kind']}: {proposal['reason']}")
    _print_fact("fact " if proposal["kind"] == "new-fact" else "older", proposal["older"])
    _print_fact("newer", proposal["newer"])
    if proposal["kind"] == "new-fact":
        _print_new_fact(proposal)
    if proposal["payload"].get("opinion"):
        print(f"  opinion of {proposal['model']}: {proposal['payload']['opinion']}")
    if proposal["status"] == "open":
        print(f"  suggested: {proposal['resolution'] or 'none, choose with --resolution'}")
    elif proposal["decision"] or proposal["decided_by"]:
        print(f"  decided {proposal['decided_at'][:10]} by {proposal['decided_by']}: {proposal['decision']}")


# List, show, accept or reject proposals.
def cmd_review(args, runtime):
    db = runtime["db"]
    if args.action == "list":
        status = None if args.status == "all" else args.status
        found = review.queue(db, status, args.limit)
        if args.json:
            print_json(found)
            return 0
        if not found:
            print("nothing to review")
        for proposal in found:
            _print_proposal(proposal)
        return 0
    if args.proposal_id is None:
        print("this action needs a proposal id", file=sys.stderr)
        return 2
    if args.action == "show":
        proposal = review.show(db, args.proposal_id)
    elif args.action == "accept":
        proposal = review.accept(db, args.proposal_id, resolution=args.resolution, date=args.date,
                                 embedder=runtime["embedder"], config=runtime["config"])
    else:
        proposal = review.reject(db, args.proposal_id, reason=args.reason)
    if args.json:
        print_json(proposal)
    else:
        _print_proposal(proposal)
    return 0
