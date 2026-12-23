"""Telling Italian from English. Synthetic sentences only."""

import pytest

from knowledge_os.language import language, languages_differ


@pytest.mark.parametrize("text, expected", [
    ("Preferisco sempre il tè verde la mattina.", "Italian"),
    ("L’utente vive all'estero", "Italian"),
    ("The API port is 9090", "English"),
    ("I don't use tabs and never will", "English"),
    ("Uso Python", None),
    ("Leggo The Economist", None),
    ("Il team usa the new API", None),
    ("kos ingest --force", None),
    ("", None),
])
def test_language_is_named_only_when_clear(text, expected):
    assert language(text) == expected


def test_only_two_clear_languages_differ():
    assert languages_differ("The user always drinks tea", "L'utente beve sempre il tè")
    assert not languages_differ("The user always drinks tea", "The user prefers tea")
    assert not languages_differ("Uso Python", "The user always uses Python")
