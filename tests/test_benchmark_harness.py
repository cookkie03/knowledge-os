"""
Unit tests for benchmark harness, chunkers and choice rule formulas.
Uses only synthetic data.
"""
import pytest
import numpy as np
from bench.config import compute_quality, compute_score
from bench.chunker import (
    count_tokens, compute_chunk_hash, chunk_text_tokens,
    chunk_markdown_structural, apply_contextual_header
)
from bench.synthetic_fixtures import SYNTHETIC_CHUNKS, SYNTHETIC_QUERIES

def test_choice_rule_computation():
    # Test formula: Q = 0.5 * MRR + 0.5 * Recall@10
    # S = Q - 0.01 * (exp(t / 2) - 1)
    q = compute_quality(mrr=0.8, recall10=0.9)
    assert pytest.approx(q, 0.001) == 0.85

    # Speed penalty with t = 1.0 second
    s = compute_score(quality=q, seconds_per_chunk=1.0)
    # penalty = 0.01 * (exp(0.5) - 1) = 0.01 * (1.6487 - 1) = 0.006487
    assert s < q
    assert pytest.approx(s, 0.001) == 0.8435

def test_chunk_hash_reproducibility():
    text1 = "Knowledge OS semantic retrieval with local embeddings."
    text2 = "  knowledge os   semantic retrieval with local embeddings. \n"
    h1 = compute_chunk_hash(text1)
    h2 = compute_chunk_hash(text2)
    assert h1 == h2
    assert len(h1) == 16

def test_structural_markdown_chunking():
    md = """# Introduction
This is a section with a table:

| Name | Role | Score |
|---|---|---|
| Alice | Admin | 100 |
| Bob | User | 85 |

And some python code:
```python
def retrieve():
    return [1, 2, 3]
```

Final closing paragraph.
"""
    records = chunk_markdown_structural(md, file_uri="test://sample.md", target_tokens=100)
    assert len(records) >= 1
    # Check that code block is intact
    full_text = " ".join(r["text"] for r in records)
    assert "def retrieve():" in full_text
    assert "| Alice | Admin | 100 |" in full_text
    assert len(records[0]["sources"]) == 1
    assert records[0]["sources"][0]["uri"] == "test://sample.md"

def test_contextual_header():
    chunk = {"text": "Original message body"}
    res = apply_contextual_header(chunk, title="Meeting Notes", source="notion", date="2026-11-30")
    assert "[SOURCE: notion | DATE: 2026-11-30 | TITLE: Meeting Notes]" in res["text_with_header"]
    assert "Original message body" in res["text_with_header"]
