import random
import string
import time

from knowledge_os.scrub import REDACTED, scrub
from knowledge_os.text import content_hash, iso_from_epoch, normalize, preview

# Synthetic secrets only: shapes match real token formats, values are random.
FAKE_OPENAI = "sk-proj-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4"
FAKE_GITHUB = "ghp_" + "A" * 36
FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
FAKE_NOTION = "ntn_" + "x" * 46


def test_normalize_and_hash_ignore_whitespace_and_composition():
    assert normalize("  a\n\n b\t c ") == "a b c"
    composed = "café"
    decomposed = "café"
    assert content_hash(composed) == content_hash(decomposed)
    assert content_hash("a  b") == content_hash("a\nb")
    assert content_hash("a b") != content_hash("a c")


def test_iso_from_epoch_tolerates_garbage():
    assert iso_from_epoch(0) == "1970-01-01T00:00:00+00:00"
    assert iso_from_epoch("1700000000.5").startswith("2023-11-14")
    assert iso_from_epoch(None) is None
    assert iso_from_epoch("not a number") is None


def test_preview_cuts_on_word_boundary():
    text = "one two three four five six seven"
    result = preview(text, 15)
    assert result.endswith("…")
    assert len(result) <= 16
    assert preview("short", 15) == "short"


def test_scrub_known_token_formats():
    text = f"keys: {FAKE_OPENAI} {FAKE_GITHUB} {FAKE_AWS} {FAKE_NOTION} done"
    result = scrub(text)
    for secret in (FAKE_OPENAI, FAKE_GITHUB, FAKE_AWS, FAKE_NOTION):
        assert secret not in result
    assert result.startswith("keys: ") and result.endswith(" done")


def test_scrub_labelled_credentials_keep_label():
    text = "Login : 12345678\nPassword : hunt3r2\napi_key=abcdef123456"
    result = scrub(text)
    assert "hunt3r2" not in result
    assert "abcdef123456" not in result
    assert "Password : " + REDACTED in result
    assert "Login : 12345678" in result


def test_scrub_url_credentials_and_bearer_and_private_key():
    key = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----"
    text = f"postgres://admin:s3cretpass@db.example.org/x\nAuthorization: Bearer abcdefghijklmnop123456\n{key}"
    result = scrub(text)
    assert "s3cretpass" not in result
    assert "postgres://admin:" in result
    assert "abcdefghijklmnop123456" not in result
    assert "MIIEow" not in result


def test_scrub_leaves_prose_and_placeholders_alone():
    text = "The token: required. Set password: <password> in the form. We discussed api keys."
    assert scrub(text) == text


def test_scrub_is_idempotent():
    text = f"Password: hunter22 and {FAKE_GITHUB}"
    once = scrub(text)
    assert scrub(once) == once


def test_truncated_private_key_is_redacted():
    # D4: a key pasted without its END line must not leak its body.
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\nVJTUt9Us8cKjMzEfYyjiWA4R4/M2bS1GB4t7NXp98C3SC6dV"
    text = "here is my key\n-----BEGIN RSA PRIVATE KEY-----\n" + body + "\n\nthanks for the help"
    clean = scrub(text)
    assert "MIIEvQIBADAN" not in clean and "NXp98C3SC6dV" not in clean
    assert clean.startswith("here is my key\n") and clean.endswith("thanks for the help")
    assert scrub(clean) == clean


# A reproducible random key: the generator is seeded, so nothing here is real.
def _random_key(generator, alphabet, length):
    characters = []
    for _ in range(length):
        characters.append(generator.choice(alphabet))
    return "".join(characters)


def test_unlabelled_random_keys_are_redacted():
    # Issue #28. The rule is statistical, so the test asks for a share, not all.
    generator = random.Random(28)
    base62 = string.ascii_letters + string.digits
    samples = (
        (base62, 24, 0.93),
        (base62, 40, 0.98),
        (base62 + "-_", 40, 0.95),
        (base62 + "+/", 40, 0.93),
        (string.ascii_lowercase + string.digits, 40, 0.93),
    )
    for alphabet, length, wanted in samples:
        caught = 0
        for _ in range(500):
            key = _random_key(generator, alphabet, length)
            if scrub(f"use this one: {key}.") == f"use this one: {REDACTED}.":
                caught += 1
        assert caught / 500 >= wanted, (length, wanted, caught)


def test_random_keys_are_redacted_wherever_they_are_pasted():
    key = "q7Xv2LmZ9aKd4RtY8wBn3HsJ6cPf"
    for text in (f"{key}", f"`{key}`", f'"{key}"', f"MY_SERVICE={key}", f"- {key}\n", f"({key}), then", f"{key}=="):
        clean = scrub(text)
        assert key not in clean and REDACTED in clean, text


def test_random_looking_identifiers_are_kept():
    # What people search for: ids, hashes, paths, URLs, names.
    digest = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    texts = [
        "id 3f2b8c1e-9a4d-4c7b-8e21-5d6f7a8b9c0d",
        "conversation-3f2b8c1e-9a4d-4c7b-8e21-5d6f7a8b9c0d",
        "```\ncommit 4b825dc642cb6eb9a060e54bf8d69288fbee4904\n```",
        f"sha256:{digest} and {digest}",
        f"/var/cache/objects/{digest}/q7Xv2LmZ9aKd4RtY8wBn3HsJ6cPf",
        "assets/q7Xv2LmZ9aKd4RtY8wBn3HsJ6cPf",
        "q7Xv2LmZ9aKd4RtY8wBn3HsJ6cPf.png",
        "https://example.org/d/q7Xv2LmZ9aKd4RtY8wBn3HsJ6cPf/edit?tab=1",
        "integrity sha512-q7Xv2LmZ9aKd4RtY8wBn3HsJ6cPfq7Xv2LmZ9aKd4RtY8w==",
        "call_q7Xv2LmZ9aKd4RtY8wBn3HsJ",
        "getElementById2ForCurrentUser test_scrub_known_token_formats_v2",
        "Llama-3-70B-Instruct-Q4-K-M-GGUF 2026-12-22-weekly-planning-notes",
        "00000000000000000000 ==================== aaaaaaaaaaaaaaaaaaaaaaaa",
    ]
    for text in texts:
        assert scrub(text) == text


def test_scrub_is_idempotent_next_to_random_keys():
    generator = random.Random(29)
    pieces = ["q7Xv2LmZ9aKd4RtY8wBn3HsJ6cPf", "password: ", "token=", "https://", "user:pw@", "bearer ", "/", ".",
              "-", "=", " ", "\n", "a.b", REDACTED, "sk-", "words", "call_", "\"", FAKE_GITHUB]
    for _ in range(3000):
        text = "".join(generator.choice(pieces) for _ in range(8))
        once = scrub(text)
        assert scrub(once) == once, text


def test_scrub_stays_fast_on_long_runs():
    # A quadratic pattern needs minutes here; a linear one well under a second.
    started = time.monotonic()
    for unit in ("a-", "Ab1/", "a.b", "q7Xv2LmZ9a"):
        scrub(unit * (200_000 // len(unit)))
    assert time.monotonic() - started < 20
