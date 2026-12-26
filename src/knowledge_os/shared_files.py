"""Permissions of files that several accounts read and write in one data folder.

``tempfile.mkstemp`` and ``mkdtemp`` create private entries (0600, 0700). When
the folder shares through a default ACL, that mode also empties the ACL mask,
so the other account loses access to the file the atomic rename publishes.

Secrets must not go through here: they stay private on purpose.
"""

import os
import stat


# Give a new file or folder the group access of the folder that holds it, and
# nothing to "others". With an ACL, the folder's group bits are its mask, so
# this restores the mask and leaves the choice of accounts to the ACL. A folder
# closed to the group keeps the entry private. Call it before the rename, so no
# reader ever sees the private mode.
def share(path):
    parent = os.stat(os.path.dirname(os.path.abspath(path))).st_mode
    if os.path.isdir(path):
        mode = 0o700 | (parent & (0o070 | stat.S_ISGID))
    else:
        mode = 0o600 | (parent & 0o060)
    os.chmod(path, mode)
