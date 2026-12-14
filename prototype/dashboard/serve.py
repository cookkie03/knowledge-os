"""PROTOTYPE, throwaway: serve the dashboard variants on loopback.

Run: python prototype/dashboard/serve.py [port]   (default 8799)
Open http://127.0.0.1:8799/?variant=A  (B, C, D; arrow keys switch).
The page uses synthetic data only and never touches the real database.
"""

import functools
import http.server
import sys
from pathlib import Path

port = int(sys.argv[1]) if len(sys.argv) > 1 else 8799
handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(Path(__file__).parent))
# Loopback only, as ADR 5 requires for the real dashboard.
server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
print(f"PROTOTYPE dashboard on http://127.0.0.1:{port}/?variant=A")
server.serve_forever()
