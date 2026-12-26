"""Errors an adapter raises to steer the ingest."""


class SourceUnavailable(RuntimeError):
    """The whole origin cannot be used right now (offline, token revoked).

    Raised from ``load``, it aborts the source instead of counting one failed
    document: every following document would fail the same way. Nothing is
    deleted, and the next run continues where this one stopped.
    """


class SourceAbsent(FileNotFoundError):
    """The program a session source reads is not installed for this account.

    A capture skips the source; a full ingest reports it like any failure.
    """
