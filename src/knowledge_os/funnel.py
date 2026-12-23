"""Recognises requests that came from the internet through Tailscale Funnel.

Used by the servers that have no login: the dashboard (ADR 5) and the HTTP MCP
server while public mode is off (ADR 19). Tailscale adds the header when it
forwards a Funnel request to a web server, and not to requests from the
tailnet. It cannot see a raw TCP Funnel (`--tcp`), which carries no headers of
Tailscale: this check catches a mistake, it is not a login.
"""

FUNNEL_HEADER = "Tailscale-Funnel-Request"
FUNNEL_REFUSAL = "requests through Tailscale Funnel are refused"


# True when the header is present, whatever its value. `headers` must ignore
# case in `get`, as the header objects of both servers do.
def came_through_funnel(headers):
    return headers.get(FUNNEL_HEADER) is not None
