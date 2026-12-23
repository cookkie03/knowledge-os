"""The dashboard opens the database read-only, so it cannot upgrade an older
file the way `kos` does. This check turns the confusing "no such column" error
of such a file into a plain message."""

from ..store.db import SCHEMA_VERSION, StoreError, get_meta


# Raise StoreError (answered as 503 with this text) when the database is at an
# older schema than this program. Any `kos` command that opens the database
# for writing upgrades it in place, keeping every row.
def check(db):
    version = get_meta(db, "schema_version")
    if version is not None and int(version) < SCHEMA_VERSION:
        raise StoreError(
            f"The database is at schema {version}, but this dashboard needs schema {SCHEMA_VERSION}: "
            "it needs its upgrade. Run any kos command that writes, for example `kos init`, "
            "then reload this page."
        )
