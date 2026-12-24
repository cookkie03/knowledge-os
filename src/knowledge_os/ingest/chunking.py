"""Structure-aware chunking.

Text is split into *blocks* (paragraphs, list runs, headings, fenced code
blocks, tables) and blocks are packed greedily into chunks of about
``target_chars``. Chunks never overlap: neighbouring context is recovered at
search time from the document's own chunk sequence ("small-to-big"), and
non-overlapping chunks keep content addressing exact, because the same
paragraph always produces the same chunk wherever it appears.

Guarantees:
- a fenced code block or a table is never split unless it alone exceeds
  ``max_chars``; then it is split on line boundaries;
- a heading starts a new chunk when the current one is already half full,
  so sections tend to stay together;
- every chunk is non-empty and at most ``max_chars`` long.
"""

import re

# Raise this when the rules below cut the same text in another way: it is
# recorded in the index (index_format.py).
CHUNKING_VERSION = 1

_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^#{1,6}\s")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


# Split text into blocks. Blank lines separate blocks, except inside fenced
# code, where they belong to the code. Table rows stay in one block because
# they are consecutive non-blank lines.
def split_blocks(text):
    blocks = []
    current = []
    in_fence = False
    for line in text.replace("\r\n", "\n").split("\n"):
        if _FENCE.match(line):
            if not in_fence and current:
                blocks.append("\n".join(current))
                current = []
            current.append(line)
            in_fence = not in_fence
            if not in_fence:
                blocks.append("\n".join(current))
                current = []
            continue
        if in_fence:
            current.append(line)
            continue
        if not line.strip():
            if current:
                blocks.append("\n".join(current))
                current = []
            continue
        if _HEADING.match(line) and current:
            blocks.append("\n".join(current))
            current = []
        current.append(line)
    if current:
        blocks.append("\n".join(current))
    cleaned = []
    for block in blocks:
        block = block.strip("\n")
        if block.strip():
            cleaned.append(block)
    return cleaned


# Cut one oversized block into pieces of at most max_chars. Lines are the
# preferred cut points (code, tables, lists); a single huge line falls back to
# sentence boundaries and finally to a hard cut.
def _split_oversized(block, max_chars):
    pieces = []
    current = ""
    for line in block.split("\n"):
        parts = [line]
        if len(line) > max_chars:
            parts = _split_long_line(line, max_chars)
        for part in parts:
            candidate = part if not current else current + "\n" + part
            if len(candidate) <= max_chars:
                current = candidate
            else:
                if current:
                    pieces.append(current)
                current = part
    if current:
        pieces.append(current)
    return pieces


# Break a single line longer than max_chars at sentence ends, then hard-cut.
def _split_long_line(line, max_chars):
    pieces = []
    current = ""
    for sentence in _SENTENCE_END.split(line):
        while len(sentence) > max_chars:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(sentence[:max_chars])
            sentence = sentence[max_chars:]
        candidate = sentence if not current else current + " " + sentence
        if len(candidate) <= max_chars:
            current = candidate
        else:
            pieces.append(current)
            current = sentence
    if current:
        pieces.append(current)
    return pieces


# Pack blocks into chunks. Invariant while looping: `current` holds blocks
# whose joined length is <= target_chars, or a single block that is <= max_chars.
def chunk_text(text, target_chars=1600, max_chars=4000):
    if target_chars <= 0 or max_chars < target_chars:
        raise ValueError("need 0 < target_chars <= max_chars")
    chunks = []
    current = []
    size = 0
    for block in split_blocks(text or ""):
        if len(block) > max_chars:
            if current:
                chunks.append("\n\n".join(current))
                current = []
                size = 0
            for piece in _split_oversized(block, max_chars):
                chunks.append(piece)
            continue
        added = len(block) + (2 if current else 0)
        starts_section = _HEADING.match(block) is not None and size >= target_chars // 2
        if current and (size + added > target_chars or starts_section):
            chunks.append("\n\n".join(current))
            current = []
            size = 0
            added = len(block)
        current.append(block)
        size += added
    if current:
        chunks.append("\n\n".join(current))
    return chunks
