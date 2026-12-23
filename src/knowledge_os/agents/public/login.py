"""The login page: the owner's password is the approval of a client (ADR 19).

There is no session and no cookie. Every new client needs the password again,
so another web page has nothing to abuse in the owner's browser.
"""

import base64
import hashlib
import html
from urllib.parse import urlsplit

import anyio
from starlette.responses import HTMLResponse, RedirectResponse

from .limits import Limiter, address_key
from .settings import origin, password_matches

WINDOW_SECONDS = 15 * 60
# One address runs out long before the total, so a single attacker cannot keep
# the owner out. Many addresses can, but they do not get more guesses.
TRIES_PER_ADDRESS = 10
TRIES_IN_TOTAL = 50

STYLE = """
body{font:16px/1.5 system-ui,sans-serif;max-width:28rem;margin:12vh auto;padding:0 1rem;color:#1c1c1c;background:#fff}
input,button{font:inherit;width:100%;box-sizing:border-box;padding:.6rem;margin-top:.5rem}
.error{color:#a11}
@media(prefers-color-scheme:dark){body{color:#eee;background:#161616}.error{color:#f88}}
"""
STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()


# A page nobody can frame, cache or add scripts to. `target` is the origin the
# form may lead to: browsers apply form-action to the redirect after it too.
# Referrer-Policy is same-origin because "no-referrer" would make the browser
# send "Origin: null" with the form, which the Origin check refuses.
def _page(content, status=200, target=""):
    policy = (f"default-src 'none'; style-src 'sha256-{STYLE_HASH}'; form-action 'self' {target}; "
              "frame-ancestors 'none'; base-uri 'none'")
    headers = {
        "Content-Security-Policy": policy,
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
        "Cache-Control": "no-store",
    }
    text = ("<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>Knowledge OS</title><style>{STYLE}</style><h1>Knowledge OS</h1>{content}</html>")
    return HTMLResponse(text, status_code=status, headers=headers)


# The form. The client chose its own name, so it is escaped and presented as a
# claim; the callback host is the part the owner's configuration vouches for.
def _form(login_id, login, error="", status=200):
    callback = str(login["params"].redirect_uri)
    name = html.escape(login["client"].client_name or "without a name")
    message = f"<p class=error role=alert>{html.escape(error)}</p>" if error else ""
    content = (
        f"<p>An application that calls itself <strong>{name}</strong> asks to read and write your knowledge base. "
        f"The answer goes to <strong>{html.escape(urlsplit(callback).netloc)}</strong>.</p>"
        "<p>Continue only if you started this connection yourself, just now. Otherwise close this page.</p>"
        f"{message}<form method=post action=/login>"
        f"<input type=hidden name=request value=\"{html.escape(login_id)}\">"
        "<label>Password <input type=password name=password autocomplete=current-password required autofocus></label>"
        "<button>Allow access</button></form>"
    )
    return _page(content, status, origin(callback))


def _expired():
    return _page("<p>This login has expired. Start again from the application.</p>", 400)


class LoginPage:
    """Handles GET and POST /login."""

    def __init__(self, settings, provider, audit):
        self.settings = settings
        self.provider = provider
        self.audit = audit
        self.per_address = Limiter(TRIES_PER_ADDRESS, WINDOW_SECONDS)
        self.in_total = Limiter(TRIES_IN_TOTAL, WINDOW_SECONDS)

    async def handle(self, request):
        if request.method != "POST":
            login_id = request.query_params.get("request", "")
            login = self.provider.waiting_login(login_id)
            return _form(login_id, login) if login else _expired()

        form = await request.form()
        login_id = form.get("request")
        password = form.get("password")
        if not isinstance(login_id, str) or not isinstance(password, str):
            return _expired()
        login = self.provider.waiting_login(login_id)
        if login is None:
            return _expired()

        # Counted before the password is checked, so requests sent at the same
        # time cannot get past the limit.
        address = address_key(request)
        if not self.per_address.allow(address) or not self.in_total.allow("all"):
            reply = _form(login_id, login, "Too many attempts. Wait 15 minutes, then start again.", 429)
            reply.headers["Retry-After"] = str(WINDOW_SECONDS)
            return reply
        # scrypt is slow on purpose; in a thread it does not stop other requests.
        correct = await anyio.to_thread.run_sync(password_matches, password, self.settings["password_hash"])
        if not correct:
            self.audit.refused_login("wrong_password", address)
            return _form(login_id, login, "Wrong password.", 401)
        target = self.provider.approve(login_id)
        if target is None:
            return _expired()
        # 303 makes the browser use GET, so the password is not sent on.
        return RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})
