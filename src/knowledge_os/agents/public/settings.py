"""Checks of the [public] table that only matter when public mode is on (ADR 19).

`config.py` checks the types when any command loads the file. The checks here
run when the HTTP server starts, so an unfinished setup stops the public
server and nothing else.
"""

import hashlib
import hmac
from urllib.parse import urlsplit

from ...config import ConfigError

# Cost of one password check: about 16 MB and some tens of milliseconds.
SCRYPT = {"n": 16384, "r": 8, "p": 1}
SALT_BYTES = 16
HASH_BYTES = 64

# Characters with a meaning in the page's Content-Security-Policy header, or
# that suggest a pattern. Redirect addresses are compared exactly.
FORBIDDEN_IN_REDIRECT = " \t\r\n;,'\"<>*\\"


# Split "scrypt:<salt>:<hash>" into bytes. The error never repeats the value.
def _parse_password_hash(value):
    parts = value.split(":")
    try:
        if len(parts) != 3 or parts[0] != "scrypt":
            raise ValueError
        salt = bytes.fromhex(parts[1])
        digest = bytes.fromhex(parts[2])
        if len(salt) != SALT_BYTES or len(digest) != HASH_BYTES:
            raise ValueError
    except ValueError:
        raise ConfigError("public.password_hash is missing or malformed; "
                          "create it as the user guide shows (Public access)") from None
    return salt, digest


# True when `password` is the owner's. Compared in constant time.
def password_matches(password, password_hash):
    salt, expected = _parse_password_hash(password_hash)
    actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, dklen=HASH_BYTES, **SCRYPT)
    return hmac.compare_digest(actual, expected)


# Split an address, turning a malformed one (such as a bad port) into a
# configuration error that names the setting.
def _split(name, value):
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - reading the port is what validates it
    except ValueError as error:
        raise ConfigError(f"{name} {value!r}: {error}") from None
    if not parts.hostname or parts.username is not None or parts.password is not None or "#" in value:
        raise ConfigError(f"{name} {value!r} must be a full address without user name or fragment")
    return parts


# Refuse to start a public server that would be open or half configured.
# `path` is where this server publishes MCP.
def check_public_settings(settings, path):
    url = _split("public.url", settings["url"])
    if url.scheme != "https" or "?" in settings["url"]:
        raise ConfigError("public.url must be an https:// address without a query")
    if url.path != path or path == "/":
        raise ConfigError(f"public.url must end with the path of this server, {path!r}, and not be the bare host")
    _parse_password_hash(settings["password_hash"])
    if not settings["redirect_uris"]:
        raise ConfigError("public.redirect_uris is empty: list the callback address of each client you will connect")
    for uri in settings["redirect_uris"]:
        parts = _split("public.redirect_uris entry", uri)
        for char in FORBIDDEN_IN_REDIRECT:
            if char in uri:
                raise ConfigError(f"public.redirect_uris entry {uri!r} must be one exact address, without wildcards")
        on_this_device = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")
        if parts.scheme != "https" and not on_this_device:
            raise ConfigError(f"public.redirect_uris entry {uri!r} must use https, or http on localhost")


# "https://host[:port]" of an address: the OAuth issuer, and the origin the
# login page may send the browser to.
def origin(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"
