"""Zero-dependency Reciprocal Rank Fusion (RRF) + Contextual Markdown Chunker for Production RAG."""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Iterable, List, Tuple


def chunk_markdown_with_headers(
    text: str,
    max_chars: int = 1600,
    overlap_chars: int = 200,
) -> List[dict]:
    """Split Markdown by headings and prepend the parent heading to every chunk."""
    sections = re.split(r"(?m)^(?=#{1,3}\s+)", text.strip())
    chunks: List[dict] = []
    for section in sections:
        section = section.strip()
        if not section:
            continue
        lines = section.splitlines()
        header = lines[0].strip() if lines[0].startswith("#") else "Document"
        body = "\n".join(lines[1:]).strip() if lines[0].startswith("#") else section
        if not body:
            continue

        step = max(1, max_chars - overlap_chars)
        for start in range(0, len(body), step):
            piece = body[start : start + max_chars].strip()
            if piece:
                chunks.append({"header": header, "text": f"{header}\n\n{piece}"})
            if start + max_chars >= len(body):
                break
    return chunks


def rrf_merge(
    ranked_lists: Iterable[List[str]],
    k: int = 60,
    top_n: int = 10,
) -> List[Tuple[str, float]]:
    """Fuse dense vector rankings + sparse BM25 rankings using Reciprocal Rank Fusion."""
    scores: dict[str, float] = defaultdict(float)
    for ranking in ranked_lists:
        for rank, doc_id in enumerate(ranking, start=1):
            scores[doc_id] += 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:top_n]


if __name__ == "__main__":
    sample = """# Auth Service
ERR-4049 occurs when the JWT clock skew exceeds 60 seconds. Sync NTP on the API node.

## Retry Policy
Only retry HTTP 429, 502, and 503 with exponential backoff. Never retry 401 blindly.
"""
    docs = chunk_markdown_with_headers(sample)
    dense_hits = ["doc_retry", "doc_auth", "doc_misc"]
    bm25_hits = ["doc_auth", "doc_misc", "doc_logs"]
    print("Chunks:", len(docs))
    print("RRF Top:", rrf_merge([dense_hits, bm25_hits], k=60, top_n=3))
