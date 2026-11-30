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

def chunk_text_tokens(text: str, target_tokens: int = 500, overlap_tokens: int = 50) -> list[str]:
    """Token-based slicing with overlap."""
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

def chunk_markdown_structural(content: str, file_uri: str, target_tokens: int = 500, overlap_tokens: int = 50) -> list[dict]:
    """
    Structure-aware Markdown chunker:
    - Never splits inside code blocks (```...```) or tables (|...|).
    - Splits on headings (#, ##, ###) when size limits are reached.
    """
    lines = content.split("\n")
    blocks = []
    curr_block = []
    in_code_fence = False
    in_table = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            curr_block.append(line)
            if not in_code_fence:
                blocks.append("\n".join(curr_block))
                curr_block = []
            continue

        if in_code_fence:
            curr_block.append(line)
            continue

        if stripped.startswith("|") and stripped.endswith("|"):
            in_table = True
            curr_block.append(line)
            continue
        elif in_table:
            in_table = False
            blocks.append("\n".join(curr_block))
            curr_block = []

        if re.match(r'^#{1,4}\s+', stripped):
            if curr_block:
                blocks.append("\n".join(curr_block))
                curr_block = []
            curr_block.append(line)
            continue

        if not stripped and curr_block:
            blocks.append("\n".join(curr_block))
            curr_block = []
            continue

        curr_block.append(line)

    if curr_block:
        blocks.append("\n".join(curr_block))

    # Group blocks up to target_tokens
    chunks = []
    curr_chunk = []
    curr_tokens = 0

    for b in blocks:
        b_clean = b.strip()
        if not b_clean:
            continue
        b_tokens = count_tokens(b_clean)

        if b_tokens > target_tokens:
            if curr_chunk:
                chunks.append("\n\n".join(curr_chunk))
                curr_chunk = []
                curr_tokens = 0
            sub_pieces = chunk_text_tokens(b_clean, target_tokens, overlap_tokens)
            chunks.extend(sub_pieces)
            continue

        if curr_tokens + b_tokens > target_tokens:
            if curr_chunk:
                chunks.append("\n\n".join(curr_chunk))
                curr_chunk = [b_clean]
                curr_tokens = b_tokens
            else:
                curr_chunk = [b_clean]
                curr_tokens = b_tokens
        else:
            curr_chunk.append(b_clean)
            curr_tokens += b_tokens

    if curr_chunk:
        chunks.append("\n\n".join(curr_chunk))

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
