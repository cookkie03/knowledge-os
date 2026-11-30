"""
Chunking algorithms for Knowledge OS:
- Baseline chunking (~500 tokens, ~50 overlap)
- Contextual header chunking
- Structure-aware chunking (messages boundaries, markdown headings/tables/codeblocks)
- Provenance & content-addressed hashing (Issue #23)
"""
import re
import hashlib
import tiktoken

enc = tiktoken.get_encoding("cl100k_base")

def count_tokens(text: str) -> int:
    return len(enc.encode(text, disallowed_special=()))

def normalize_text_for_hash(text: str) -> str:
    """Normalizes text (lowercase, whitespace collapse) for content-addressing."""
    cleaned = re.sub(r'\s+', ' ', text.strip().lower())
    return cleaned

def compute_chunk_hash(text: str) -> str:
    """Computes content-addressed sha256 hash of normalized text."""
    norm = normalize_text_for_hash(text)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]

def validate_chunk_params(target_tokens: int, overlap_tokens: int) -> None:
    """Raises ValueError unless target_tokens > 0 and 0 <= overlap_tokens < target_tokens."""
    if target_tokens <= 0:
        raise ValueError(f"target_tokens must be > 0 (got {target_tokens})")
    if overlap_tokens < 0 or overlap_tokens >= target_tokens:
        raise ValueError(
            f"overlap_tokens must satisfy 0 <= overlap_tokens < target_tokens "
            f"(got overlap_tokens={overlap_tokens}, target_tokens={target_tokens})"
        )

def chunk_text_tokens(text: str, target_tokens: int = 500, overlap_tokens: int = 50) -> list[str]:
    """Token-based slicing with overlap. Raises ValueError on invalid parameters."""
    validate_chunk_params(target_tokens, overlap_tokens)
    if not text.strip():
        return []
    tokens = enc.encode(text, disallowed_special=())
    if len(tokens) <= target_tokens:
        return [text]

    chunks = []
    start = 0
    while start < len(tokens):
        end = min(start + target_tokens, len(tokens))
        chunk_str = enc.decode(tokens[start:end])
        chunks.append(chunk_str)
        if end >= len(tokens):
            break
        start += target_tokens - overlap_tokens
    return chunks

def chunk_conversation_baseline(messages: list[dict], target_tokens: int = 500, overlap_tokens: int = 50) -> list[dict]:
    """Baseline conversation chunker."""
    validate_chunk_params(target_tokens, overlap_tokens)
    chunks = []
    curr_msgs = []
    curr_tokens = 0

    for msg in messages:
        t_clean = (msg.get("text") or "").strip()
        if not t_clean:
            continue
        m_tokens = count_tokens(t_clean)

        if m_tokens > target_tokens:
            if curr_msgs:
                combined_text = "\n\n".join(f"[{m['role'].upper()}]: {m['text']}" for m in curr_msgs)
                chunks.append({
                    "conversation_id": curr_msgs[0]["conversation_id"],
                    "role": curr_msgs[-1]["role"],
                    "date": curr_msgs[-1]["date"],
                    "text": combined_text,
                    "token_count": count_tokens(combined_text)
                })
                curr_msgs = []
                curr_tokens = 0

            sub_pieces = chunk_text_tokens(t_clean, target_tokens, overlap_tokens)
            for sp in sub_pieces:
                sp_text = f"[{msg['role'].upper()}]: {sp}"
                chunks.append({
                    "conversation_id": msg["conversation_id"],
                    "role": msg["role"],
                    "date": msg["date"],
                    "text": sp_text,
                    "token_count": count_tokens(sp_text)
                })
            continue

        if curr_tokens + m_tokens > target_tokens:
            if curr_msgs:
                combined_text = "\n\n".join(f"[{m['role'].upper()}]: {m['text']}" for m in curr_msgs)
                chunks.append({
                    "conversation_id": curr_msgs[0]["conversation_id"],
                    "role": curr_msgs[-1]["role"],
                    "date": curr_msgs[-1]["date"],
                    "text": combined_text,
                    "token_count": count_tokens(combined_text)
                })
                last_m_tokens = count_tokens(curr_msgs[-1]["text"])
                if last_m_tokens <= overlap_tokens * 2:
                    curr_msgs = [curr_msgs[-1], msg]
                    curr_tokens = last_m_tokens + m_tokens
                else:
                    curr_msgs = [msg]
                    curr_tokens = m_tokens
            else:
                curr_msgs = [msg]
                curr_tokens = m_tokens
        else:
            curr_msgs.append(msg)
            curr_tokens += m_tokens

    if curr_msgs:
        combined_text = "\n\n".join(f"[{m['role'].upper()}]: {m['text']}" for m in curr_msgs)
        chunks.append({
            "conversation_id": curr_msgs[0]["conversation_id"],
            "role": curr_msgs[-1]["role"],
            "date": curr_msgs[-1]["date"],
            "text": combined_text,
            "token_count": count_tokens(combined_text)
        })

    return chunks

def apply_contextual_header(chunk_dict: dict, title: str, source: str, date: str) -> dict:
    """Prepends contextual header: [SOURCE: ... | DATE: ... | TITLE: ...]."""
    header = f"[SOURCE: {source} | DATE: {date} | TITLE: {title}]\n"
    new_chunk = dict(chunk_dict)
    new_chunk["text_with_header"] = header + chunk_dict["text"]
    return new_chunk

_FENCE_OPEN_RE = re.compile(r'^(\s*)(`{3,})(.*)$')
_TABLE_SEP_RE = re.compile(r'^\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?$')
DEFAULT_HARD_MAX_TOKENS = 3000


def _is_table_line(stripped: str) -> bool:
    return len(stripped) >= 2 and stripped.startswith("|") and stripped.endswith("|")


def _parse_markdown_blocks(content: str) -> list[dict]:
    """
    Splits Markdown into typed blocks: {"type": "text"|"code"|"table", "lines": [...]}.
    Code blocks carry "open" (the opening fence line) and "ticks" (fence length).
    An unterminated fence at EOF is closed so that no fence is ever left unmatched.
    """
    blocks: list[dict] = []
    text_lines: list[str] = []
    table_lines: list[str] = []
    code_lines: list[str] = []
    code_open = ""
    code_ticks = 0
    in_code = False

    def flush_text():
        nonlocal text_lines
        if any(l.strip() for l in text_lines):
            blocks.append({"type": "text", "lines": text_lines})
        text_lines = []

    def flush_table():
        nonlocal table_lines
        if table_lines:
            blocks.append({"type": "table", "lines": table_lines})
        table_lines = []

    for line in content.split("\n"):
        stripped = line.strip()
        if in_code:
            m = re.match(r'^\s*(`{3,})\s*$', line)
            if m and len(m.group(1)) >= code_ticks:
                blocks.append({"type": "code", "open": code_open, "ticks": code_ticks, "lines": code_lines})
                code_lines, in_code = [], False
            else:
                code_lines.append(line)
            continue

        m = _FENCE_OPEN_RE.match(line)
        if m:
            flush_text()
            flush_table()
            in_code, code_open, code_ticks, code_lines = True, line.strip(), len(m.group(2)), []
            continue

        if _is_table_line(stripped):
            flush_text()
            table_lines.append(line)
            continue
        flush_table()

        if re.match(r'^#{1,4}\s+', stripped):
            flush_text()
            text_lines.append(line)
            continue

        if not stripped:
            flush_text()
            continue

        text_lines.append(line)

    if in_code:
        blocks.append({"type": "code", "open": code_open, "ticks": code_ticks, "lines": code_lines})
    flush_text()
    flush_table()
    return blocks


def _render_block(block: dict) -> str:
    if block["type"] == "code":
        return "\n".join([block["open"], *block["lines"], "`" * block["ticks"]]).strip()
    return "\n".join(block["lines"]).strip()


def _split_lines_to_parts(lines: list[str], prefix: list[str], suffix: list[str], max_tokens: int) -> list[str]:
    """
    Greedy split at LINE boundaries. Every part is prefix + lines + suffix and fits in
    max_tokens, except when a single line alone is larger than the budget: such a line
    is emitted on its own (lines are never cut mid-way).
    """
    def render(ls):
        return "\n".join([*prefix, *ls, *suffix])

    overhead = count_tokens(render([]))
    line_cost = [count_tokens(l + "\n") for l in lines]
    parts: list[str] = []
    i = 0
    while i < len(lines):
        j, used = i, overhead
        while j < len(lines) and (j == i or used + line_cost[j] <= max_tokens):
            used += line_cost[j]
            j += 1
        # Verify with the real tokenizer (joined text may tokenize slightly differently)
        while j - i > 1 and count_tokens(render(lines[i:j])) > max_tokens:
            j -= 1
        parts.append(render(lines[i:j]))
        i = j
    return parts


def _split_oversized_block(block: dict, hard_max_tokens: int) -> list[str]:
    """Splits a code/table block that exceeds hard_max_tokens, re-wrapping each part."""
    lines = block["lines"]
    if block["type"] == "code":
        return _split_lines_to_parts(lines, [block["open"]], ["`" * block["ticks"]], hard_max_tokens)
    # table: repeat header row (+ separator row when present) in every part
    header = [lines[0]]
    body = lines[1:]
    if body and _TABLE_SEP_RE.match(body[0].strip()):
        header.append(body[0])
        body = body[1:]
    if not body:
        return ["\n".join(lines)]
    return _split_lines_to_parts(body, header, [], hard_max_tokens)


def chunk_markdown_structural(content: str, file_uri: str, target_tokens: int = 500,
                              overlap_tokens: int = 50,
                              hard_max_tokens: int = DEFAULT_HARD_MAX_TOKENS) -> list[dict]:
    """
    Structure-aware Markdown chunker:
    - Headings start a new block; small blocks are packed together up to target_tokens.
    - A fenced code block or table larger than target_tokens is kept whole in ONE chunk
      up to hard_max_tokens (default 3000, below the 4096 embedding context).
    - Above hard_max_tokens it is split at line boundaries only (never mid-line); each
      part is re-wrapped in its own fence (same language tag) or repeats the table
      header row, so no fence is ever left unmatched. A single line longer than
      hard_max_tokens is emitted alone, uncut.
    - Oversized plain text falls back to token slicing with overlap.
    """
    validate_chunk_params(target_tokens, overlap_tokens)
    if hard_max_tokens < target_tokens:
        raise ValueError("hard_max_tokens must be >= target_tokens")

    blocks = _parse_markdown_blocks(content)

    chunks: list[str] = []
    curr_chunk: list[str] = []
    curr_tokens = 0

    def flush():
        nonlocal curr_chunk, curr_tokens
        if curr_chunk:
            chunks.append("\n\n".join(curr_chunk))
        curr_chunk, curr_tokens = [], 0

    for blk in blocks:
        b_clean = _render_block(blk)
        if not b_clean:
            continue
        b_tokens = count_tokens(b_clean)

        if b_tokens > target_tokens:
            flush()
            if blk["type"] == "text":
                chunks.extend(chunk_text_tokens(b_clean, target_tokens, overlap_tokens))
            elif b_tokens <= hard_max_tokens:
                chunks.append(b_clean)
            else:
                chunks.extend(_split_oversized_block(blk, hard_max_tokens))
            continue

        if curr_tokens + b_tokens > target_tokens:
            flush()
        curr_chunk.append(b_clean)
        curr_tokens += b_tokens

    flush()

    # Build provenance records
    records = []
    for pos, c_text in enumerate(chunks):
        cid = compute_chunk_hash(c_text)
        records.append({
            "chunk_id": cid,
            "text": c_text,
            "token_count": count_tokens(c_text),
            "sources": [{
                "source_type": "filesystem_markdown",
                "uri": file_uri,
                "position": pos
            }]
        })
    return records
