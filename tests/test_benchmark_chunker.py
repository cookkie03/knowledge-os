"""Synthetic tests for bench.chunker (structural chunking, parameter validation)."""
import re
import pytest
from bench.chunker import (
    count_tokens, chunk_text_tokens, chunk_conversation_baseline, chunk_markdown_structural,
)


def _code(n_lines, lang="python"):
    body = "\n".join(f"value_{i} = compute({i}, 'alpha beta gamma')" for i in range(n_lines))
    return f"```{lang}\n{body}\n```"


def _fences_balanced(text: str) -> bool:
    fences = [l for l in text.split("\n") if re.match(r"^\s*```", l)]
    return len(fences) % 2 == 0


# ---- parameter validation (fix 4) ----

@pytest.mark.parametrize("target,overlap", [(0, 0), (-5, 0), (10, 10), (10, 11), (10, -1)])
def test_chunk_text_tokens_rejects_invalid_params(target, overlap):
    with pytest.raises(ValueError):
        chunk_text_tokens("some text " * 50, target_tokens=target, overlap_tokens=overlap)


def test_chunk_text_tokens_validates_even_for_short_or_empty_text():
    with pytest.raises(ValueError):
        chunk_text_tokens("", target_tokens=10, overlap_tokens=10)


def test_callers_validate_params():
    with pytest.raises(ValueError):
        chunk_conversation_baseline([], target_tokens=10, overlap_tokens=10)
    with pytest.raises(ValueError):
        chunk_markdown_structural("# t\nbody", "x://a.md", target_tokens=10, overlap_tokens=10)


def test_chunk_text_tokens_valid_terminates_with_overlap():
    text = " ".join(f"word{i}" for i in range(300))
    chunks = chunk_text_tokens(text, target_tokens=50, overlap_tokens=10)
    assert len(chunks) > 1
    assert all(count_tokens(c) <= 50 for c in chunks)


# ---- structural chunker (fix 3) ----

def test_small_code_block_kept_whole():
    md = "# T\n\n" + _code(3) + "\n\nTail."
    recs = chunk_markdown_structural(md, "x://a.md", target_tokens=200)
    joined = "\n".join(r["text"] for r in recs)
    assert _code(3) in joined
    assert all(_fences_balanced(r["text"]) for r in recs)


def test_oversized_code_block_under_hard_max_stays_in_one_chunk():
    block = _code(40)
    assert count_tokens(block) > 100
    md = "Intro paragraph.\n\n" + block + "\n\nOutro paragraph."
    recs = chunk_markdown_structural(md, "x://a.md", target_tokens=100, overlap_tokens=10,
                                     hard_max_tokens=count_tokens(block) + 50)
    holders = [r for r in recs if "value_0 =" in r["text"]]
    assert len(holders) == 1
    assert block in holders[0]["text"]
    assert "value_39 =" in holders[0]["text"]
    assert all(_fences_balanced(r["text"]) for r in recs)


def test_code_block_above_hard_max_split_on_lines_and_rewrapped():
    block = _code(120, lang="python")
    hard_max = 150
    assert count_tokens(block) > hard_max * 2
    recs = chunk_markdown_structural("Before.\n\n" + block + "\n\nAfter.", "x://a.md",
                                     target_tokens=60, overlap_tokens=5, hard_max_tokens=hard_max)
    code_chunks = [r["text"] for r in recs if "value_" in r["text"]]
    assert len(code_chunks) >= 3
    seen = []
    for c in code_chunks:
        assert _fences_balanced(c)
        assert c.startswith("```python\n")
        assert c.rstrip().endswith("```")
        assert count_tokens(c) <= hard_max
        for line in c.split("\n"):
            if line.startswith("value_"):
                # never cut mid-line
                assert re.fullmatch(r"value_\d+ = compute\(\d+, 'alpha beta gamma'\)", line)
                seen.append(int(line.split("_")[1].split(" ")[0]))
    assert seen == list(range(120))  # every line exactly once, in order


def test_single_overlong_line_is_emitted_uncut():
    long_line = "x = '" + "word " * 400 + "'"
    md = "```js\nshort = 1\n" + long_line + "\nshort2 = 2\n```"
    recs = chunk_markdown_structural(md, "x://a.md", target_tokens=20, overlap_tokens=2, hard_max_tokens=50)
    assert any(long_line in r["text"] for r in recs)
    assert all(_fences_balanced(r["text"]) for r in recs)


def test_unterminated_fence_is_closed():
    recs = chunk_markdown_structural("Text\n\n```python\nx = 1\ny = 2", "x://a.md", target_tokens=100)
    assert all(_fences_balanced(r["text"]) for r in recs)
    assert "x = 1" in "\n".join(r["text"] for r in recs)


def _table(n_rows):
    rows = [f"| row{i} | alpha beta | {i * 7} |" for i in range(n_rows)]
    return "| Name | Desc | Score |\n|---|---|---|\n" + "\n".join(rows)


def test_oversized_table_under_hard_max_stays_whole():
    tbl = _table(30)
    assert count_tokens(tbl) > 100
    recs = chunk_markdown_structural("Intro.\n\n" + tbl, "x://a.md", target_tokens=100,
                                     overlap_tokens=10, hard_max_tokens=count_tokens(tbl) + 10)
    holders = [r for r in recs if "| row0 |" in r["text"]]
    assert len(holders) == 1 and tbl in holders[0]["text"]


def test_table_above_hard_max_repeats_header():
    tbl = _table(80)
    hard_max = 120
    assert count_tokens(tbl) > 2 * hard_max
    recs = chunk_markdown_structural(tbl, "x://a.md", target_tokens=50, overlap_tokens=5,
                                     hard_max_tokens=hard_max)
    assert len(recs) >= 3
    rows = []
    for r in recs:
        lines = r["text"].split("\n")
        assert lines[0] == "| Name | Desc | Score |"
        assert lines[1] == "|---|---|---|"
        assert count_tokens(r["text"]) <= hard_max
        rows += [l for l in lines[2:]]
    assert rows == [f"| row{i} | alpha beta | {i * 7} |" for i in range(80)]


def test_hard_max_below_target_rejected():
    with pytest.raises(ValueError):
        chunk_markdown_structural("a", "x://a.md", target_tokens=100, overlap_tokens=10, hard_max_tokens=50)
