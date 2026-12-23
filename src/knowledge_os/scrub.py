"""Secret scrubber applied to every text before it is stored or embedded.

Chat exports and message dumps routinely contain pasted API keys and
passwords. Whatever reaches the index is later shown to agents and can leave
the machine through them, so secrets are replaced with a marker *before*
chunking: they are never written to the database nor sent to the embedder.

The patterns favour precision on well-known token formats and catch labelled
credentials ("password: ...") generically. False positives only cost a few
redacted words; false negatives leak a credential, so new formats belong here.

Secrets without a label or a known prefix are caught last, by how random they
look (issue #28, see `_looks_random`).
"""

import math
import re

REDACTED = "[REDACTED]"

# Token formats with a recognisable prefix or shape. Each pattern matches only
# the secret itself, so the surrounding sentence stays readable.
_TOKEN_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
    # A key pasted without its END line: the header plus every following
    # base64 line, up to the first blank or non-base64 line.
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:[ \t]*\r?\n[A-Za-z0-9+/=]+)*"),
    re.compile(r"\bsk-(?:ant-|proj-|or-v1-)?[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    re.compile(r"\b(?:ntn|secret)_[A-Za-z0-9]{40,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}"),
    re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_\-]{33}\b"),
    re.compile(r"(?i)(?<=bearer )[A-Za-z0-9._~+/\-]{16,}=*"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
]

# Credentials embedded in URLs: scheme://user:password@host keeps the user.
# The scheme length is bounded so long runs such as "a-a-a-..." scan quickly.
_URL_CREDENTIALS = re.compile(r"(\b[a-z][a-z0-9+.\-]{0,20}://[^\s:/@]+:)([^\s@/]+)(@)", re.IGNORECASE)

# Labelled secrets such as "Password : hunter2" or "api_key=abc". The label is
# kept so the reader knows a value existed; only the value is replaced.
_LABELLED = re.compile(
    r"(?P<label>\b(?:password|passwd|pwd|passphrase|pin|investor|secret|client[_ \-]?secret|"
    r"api[_ \-]?key|access[_ \-]?key|auth[_ \-]?token|access[_ \-]?token|refresh[_ \-]?token|"
    r"token)\b[\"']?\s*[:=]\s*[\"']?)(?P<value>[^\s\"',;]{4,})",
    re.IGNORECASE,
)

# Values that look like labelled secrets but are clearly not (placeholders,
# words used in prose such as "token: required").
_HARMLESS_VALUES = {
    "required", "optional", "none", "null", "true", "false", "redacted", "[redacted]",
    "your-api-key", "xxxx", "xxxxx", "******", "<token>", "<password>", "string",
}


# Candidates for the randomness check: runs of 20 or more base64 characters.
# The `keep` branch consumes text whose random-looking parts are identifiers,
# not secrets: URLs, data URIs and labelled digests ("sha512-...", "SHA256:...").
# A run that is part of a path, a file name, an e-mail or a dotted name is no
# candidate either (the checks around `token`). The possessive "+" and the
# bounded scheme keep the scan linear on very long runs.
_RANDOM_CANDIDATES = re.compile(
    r"(?P<keep>\b[a-z][a-z0-9+.\-]{0,20}://\S+|\bdata:\S+|\b(?:sha\d{1,3}|md5)[-:]\S+)"
    r"|(?<![A-Za-z0-9+/_\-.\\~@#%&?$])(?P<token>[A-Za-z0-9+_\-][A-Za-z0-9+/_\-]{19,}+={0,2}+)"
    r"(?![A-Za-z0-9=\\@(])(?!\.[A-Za-z0-9])",
    re.IGNORECASE,
)

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)

# Ids that agent clients print next to every tool call. They are random but
# public, and frequent in session transcripts.
_PUBLIC_ID_PREFIXES = ("call_", "toolu_", "msg_", "req_", "resp_", "chatcmpl-")

# Thresholds measured for issue #28 on random keys and on a real index of
# 109,000 chunks. Entropy alone does not work: a random key of 20 characters
# has about 4 bits per character, but so do long identifiers and words glued
# together by PDF extraction. What separates them is how often neighbouring
# characters switch between lower case, upper case and digits (_switches).
_MIN_ENTROPY = 3.6
_MIN_SWITCHES_MIXED_CASE = 0.28
_MIN_SWITCHES_SINGLE_CASE = 0.25


# Shannon entropy of a string, in bits per character.
def _entropy(text):
    total = 0.0
    for char in set(text):
        share = text.count(char) / len(text)
        total -= share * math.log2(share)
    return total


# Share of neighbouring characters that switch between lower case, upper case
# and digits. Separators are left out, and a capital followed by a lower case
# letter does not count: it is how every word starts in "getUserById".
def _switches(text):
    classes = []
    for char in text:
        if char.isdigit():
            classes.append("digit")
        elif char.isalpha():
            classes.append("lower" if char.islower() else "upper")
    switches = 0
    for index in range(1, len(classes)):
        before = classes[index - 1]
        after = classes[index]
        if before != after and not (before == "upper" and after == "lower"):
            switches += 1
    return switches / (len(classes) - 1)


# Whether a candidate looks like a generated secret rather than a name.
# Hexadecimal strings are always kept: a hex key cannot be told from a git
# SHA, a checksum or a UUID, and those are what people search for.
def _looks_random(token):
    if token.startswith(_PUBLIC_ID_PREFIXES) or _UUID.search(token):
        return False
    body = token.rstrip("=")
    longest = max(re.split(r"[-_/+]", body), key=len)
    if len(longest) < 8 or re.fullmatch(r"[0-9a-fA-F]+", longest):
        return False
    if not re.search(r"[0-9]", body):
        return False
    mixed_case = bool(re.search(r"[a-z]", body) and re.search(r"[A-Z]", body))
    if "/" in body:
        # Base64 may contain "/", but a plain word between slashes means a path.
        if not mixed_case or re.search(r"(?:^|/)[a-z]{3,}(?:/|$)", body):
            return False
    minimum = _MIN_SWITCHES_MIXED_CASE if mixed_case else _MIN_SWITCHES_SINGLE_CASE
    return _switches(body) >= minimum and _entropy(body) >= _MIN_ENTROPY


# Replace a candidate that looks random; leave everything else as it is.
def _redact_random(match):
    token = match.group("token")
    if token is None or not _looks_random(token):
        return match.group(0)
    return REDACTED


# Replace the value part of a labelled secret unless it is an obvious placeholder.
def _redact_labelled(match):
    value = match.group("value")
    if value.rstrip(".:!?)").lower() in _HARMLESS_VALUES or value.startswith(REDACTED):
        return match.group(0)
    return match.group("label") + REDACTED


# Apply every pattern once.
def _scrub_once(text):
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _URL_CREDENTIALS.sub(r"\1" + REDACTED + r"\3", text)
    text = _LABELLED.sub(_redact_labelled, text)
    return _RANDOM_CANDIDATES.sub(_redact_random, text)


# Return the text with every recognised secret replaced by REDACTED.
# The function is idempotent: scrubbing twice gives the same result. A marker
# can expose a neighbour that no pattern matched before, so passes repeat
# until nothing changes. This ends, because every pass that changes the text
# replaces some of its remaining characters with a marker. Text without
# secrets costs a single pass.
def scrub(text):
    if not text:
        return text
    while True:
        clean = _scrub_once(text)
        if clean == text:
            return clean
        text = clean
