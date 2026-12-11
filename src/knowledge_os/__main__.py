"""`python -m knowledge_os`: the same entry point as `kos` (the session-end hook spawns captures this way)."""

import sys

from .cli import main

sys.exit(main())
