"""Small helpers for the plain-text logs in the data directory.

The hooks write ``hooks.log`` and ``capture.log``; the dashboard writes
``dashboard-jobs.log`` and reads all of them. Rotation and tail reading live
here so both use the same size limit and the same safe reading rules.
"""

import os

# A log larger than this is moved to "<name>.1" (replacing the previous one)
# before the next write, so each log stays under about twice this size.
LOG_MAX_BYTES = 1024 * 1024

# Reading the end of a log never loads more than this many bytes, so a log that
# grew unexpectedly large cannot make a reader use a lot of memory.
TAIL_MAX_BYTES = 256 * 1024


# Move a log that outgrew LOG_MAX_BYTES to "<name>.1". os.replace is atomic,
# so two writers rotating at once lose at most the older rotated copy.
def rotate(path):
    try:
        if path.stat().st_size > LOG_MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except FileNotFoundError:
        pass


# Return the last `lines` lines of a text log, oldest first. A missing file
# gives an empty list. Only the final TAIL_MAX_BYTES are read; the first line
# of that window may be cut, so it is dropped unless the window is the whole
# file. Undecodable bytes are replaced rather than raising.
def tail(path, lines):
    if lines <= 0:
        return []
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - TAIL_MAX_BYTES)
            handle.seek(start)
            data = handle.read()
    except FileNotFoundError:
        return []
    text = data.decode("utf-8", errors="replace")
    result = text.splitlines()
    if start > 0 and result:
        result = result[1:]
    return result[-lines:]
