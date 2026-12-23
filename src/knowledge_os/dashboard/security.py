"""Request checks of the dashboard's network boundary (ADR 5).

The server binds to loopback and is published to the tailnet with
`tailscale serve`. These checks run on every request, in this order:

1. a request forwarded by Tailscale Funnel is refused;
2. the Host header must name an accepted host (against DNS rebinding);
3. when `allowed_logins` is set, Tailscale-User-Login must be in it;
4. a POST must come from an accepted Origin, be JSON, be small and carry the
   CSRF token embedded in the page (against cross-site request forgery).

Each check returns None when the request passes, or (status, reason).
"""

import hmac
import urllib.parse

from ..funnel import FUNNEL_REFUSAL, came_through_funnel

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
MAX_BODY_BYTES = 16 * 1024
CSRF_HEADER = "X-KOS-CSRF"

# Headers sent with every response: no caching of personal data, no sniffing,
# no framing, no referrer, and only same-origin resources.
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
}


# The set of accepted host names, lowercase: loopback names plus the
# configured ones (typically the machine's tailnet name).
def accepted_hosts(config):
    hosts = set(LOOPBACK_HOSTS)
    for name in config["dashboard"]["allowed_hosts"]:
        hosts.add(name.strip().lower())
    return hosts


# Host name of a Host header value, without port or IPv6 brackets.
def host_name(value):
    value = (value or "").strip().lower()
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end > 0 else ""
    if value.count(":") == 1:
        return value.split(":", 1)[0]
    return value


# Checks 1 to 3, run for every request including /healthz (which skips 3).
def check_common(headers, config, hosts, check_login=True):
    if came_through_funnel(headers):
        return 403, FUNNEL_REFUSAL
    if host_name(headers.get("Host")) not in hosts:
        return 403, "unexpected Host header"
    logins = config["dashboard"]["allowed_logins"]
    if check_login and logins and headers.get("Tailscale-User-Login", "") not in logins:
        return 403, "this Tailscale login is not allowed"
    return None


# Check 4, for POST requests. `length` is the declared body size.
def check_post(headers, hosts, token, length, content="application/json", max_bytes=None):
    origin = headers.get("Origin")
    if not origin:
        return 403, "missing Origin header"
    parts = urllib.parse.urlsplit(origin)
    if parts.scheme not in ("http", "https") or (parts.hostname or "") not in hosts:
        return 403, "unexpected Origin"
    content_type = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if content_type != content:
        return 403, f"Content-Type must be {content}"
    if length is None or length < 0:
        return 403, "missing Content-Length"
    if length > (MAX_BODY_BYTES if max_bytes is None else max_bytes):
        return 413, "request body too large"
    sent = headers.get(CSRF_HEADER, "")
    if not hmac.compare_digest(sent.encode("utf-8"), token.encode("utf-8")):
        return 403, "missing or wrong CSRF token"
    return None
