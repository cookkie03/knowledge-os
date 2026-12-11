"""Secret scrubber applied to every text before it is stored or embedded.

Chat exports and message dumps routinely contain pasted API keys and
passwords. Whatever reaches the index is later shown to agents and can leave
the machine through them, so secrets are replaced with a marker *before*
chunking: they are never written to the database nor sent to the embedder.

The patterns favour precision on well-known token formats and catch labelled
credentials ("password: ...") generically. False positives only cost a few
redacted words; false negatives leak a credential, so new formats belong here.
"""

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
_URL_CREDENTIALS = re.compile(r"(\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:)([^\s@/]+)(@)", re.IGNORECASE)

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


# Replace the value part of a labelled secret unless it is an obvious placeholder.
def _redact_labelled(match):
    value = match.group("value")
    if value.rstrip(".:!?)").lower() in _HARMLESS_VALUES or value.startswith(REDACTED):
        return match.group(0)
    return match.group("label") + REDACTED


# Return the text with every recognised secret replaced by REDACTED.
# The function is idempotent: scrubbing twice gives the same result.
def scrub(text):
    if not text:
        return text
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _URL_CREDENTIALS.sub(r"\1" + REDACTED + r"\3", text)
    text = _LABELLED.sub(_redact_labelled, text)
    return text
