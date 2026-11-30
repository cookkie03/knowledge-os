"""
Pure builders for the A/B pipeline variants (no Ollama, no network):
- contextual_header: embed text prefixed with the [SOURCE | DATE | TITLE] header
- structural_chunking: markdown documents chunked with chunk_markdown_structural vs baseline

Chunk dicts follow the harness schema: chunk_id, conversation_id, role, date, text, source.
Chunks of one document/conversation are contiguous and in reading order (needed by the
small-to-big neighbor expansion).
"""
import os, glob, json

try:
    from bench.chunker import apply_contextual_header, chunk_text_tokens, chunk_markdown_structural, count_tokens
except ImportError:  # pragma: no cover
    from chunker import apply_contextual_header, chunk_text_tokens, chunk_markdown_structural, count_tokens

HEADER_TEXT_KEY = "text_with_header"


def build_contextual_header_chunks(chunks, default_source="chat"):
    """
    Returns copies of `chunks` with a HEADER_TEXT_KEY field = "[SOURCE: .. | DATE: .. | TITLE: ..]\\n" + text.
    title falls back to the conversation id, source to `default_source`, date to "unknown".
    The original "text" is untouched (BM25 and identifier matching keep using it).
    """
    out = []
    for c in chunks:
        title = c.get("title") or c.get("conversation_id", "untitled")
        source = c.get("source") or default_source
        date = c.get("date") or "unknown"
        out.append(apply_contextual_header(c, title=title, source=source, date=date))
    return out


def load_markdown_docs(directory):
    """Reads *.md files from `directory`; returns [{"doc_id": stem, "content": str, "date": ""}] sorted by name."""
    docs = []
    for path in sorted(glob.glob(os.path.join(directory, "*.md"))):
        with open(path, "r", encoding="utf-8") as f:
            docs.append({"doc_id": os.path.splitext(os.path.basename(path))[0], "content": f.read(), "date": ""})
    return docs


def build_markdown_chunks(docs, mode, target_tokens=500, overlap_tokens=50, hard_max_tokens=3000):
    """
    mode "baseline": plain token slicing (chunk_text_tokens) per document.
    mode "structural": chunk_markdown_structural per document.
    Both emit harness-schema chunks with conversation_id = doc_id.
    """
    if mode not in ("baseline", "structural"):
        raise ValueError(f"unknown mode {mode!r}")
    out = []
    for d in docs:
        if mode == "baseline":
            texts = chunk_text_tokens(d["content"], target_tokens, overlap_tokens)
        else:
            recs = chunk_markdown_structural(d["content"], f"markdown://{d['doc_id']}",
                                             target_tokens, overlap_tokens, hard_max_tokens)
            texts = [r["text"] for r in recs]
        for pos, t in enumerate(texts):
            out.append({
                "chunk_id": f"{d['doc_id']}#{mode}#{pos}",
                "conversation_id": d["doc_id"],
                "role": "document",
                "date": d.get("date", ""),
                "text": t,
                "source": "markdown",
            })
    return out


def load_markdown_queries(path):
    """JSONL with the same schema as queries.jsonl; target_conversation_id = markdown doc_id."""
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]
