import pytest

from knowledge_os.ingest.chunking import chunk_text, split_blocks


def test_split_blocks_keeps_fenced_code_together():
    text = "intro\n\n```python\nx = 1\n\ny = 2\n```\n\nafter"
    blocks = split_blocks(text)
    assert blocks == ["intro", "```python\nx = 1\n\ny = 2\n```", "after"]


def test_heading_starts_a_new_block():
    blocks = split_blocks("para line\n# Heading\nbody")
    assert blocks == ["para line", "# Heading\nbody"]


def test_chunks_respect_target_and_max():
    paragraphs = []
    for index in range(30):
        paragraphs.append(f"Paragraph {index} " + "word " * 20)
    chunks = chunk_text("\n\n".join(paragraphs), target_chars=300, max_chars=600)
    assert len(chunks) > 1
    for chunk in chunks:
        assert 0 < len(chunk) <= 600
    joined = " ".join(chunks)
    for index in range(30):
        assert f"Paragraph {index} " in joined


def test_code_block_not_split_when_it_fits_max():
    code = "```\n" + "\n".join([f"line {i}" for i in range(40)]) + "\n```"
    chunks = chunk_text("before\n\n" + code + "\n\nafter", target_chars=100, max_chars=1000)
    found = []
    for chunk in chunks:
        if "line 0" in chunk:
            found.append(chunk)
    assert len(found) == 1 and "line 39" in found[0]


def test_oversized_block_is_split_on_lines_within_max():
    table = "\n".join([f"| row {i} | value {i} |" for i in range(200)])
    chunks = chunk_text(table, target_chars=200, max_chars=500)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 500
        assert not chunk.startswith(" ")


def test_single_huge_line_is_hard_cut():
    chunks = chunk_text("x" * 2500, target_chars=200, max_chars=1000)
    assert [len(chunk) for chunk in chunks] == [1000, 1000, 500]


def test_heading_starts_new_chunk_when_current_half_full():
    text = "a" * 120 + "\n\n# Section\n\nbody"
    chunks = chunk_text(text, target_chars=200, max_chars=400)
    assert chunks[0] == "a" * 120
    assert chunks[1].startswith("# Section")


def test_chunking_is_deterministic_and_handles_empty():
    text = "one\n\ntwo\n\nthree"
    assert chunk_text(text) == chunk_text(text)
    assert chunk_text("") == []
    assert chunk_text("   \n\n  ") == []


def test_invalid_parameters_rejected():
    with pytest.raises(ValueError):
        chunk_text("x", target_chars=0)
    with pytest.raises(ValueError):
        chunk_text("x", target_chars=500, max_chars=100)
