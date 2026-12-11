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
