"""parse -> chunk -> embed. Pure of any database code, shared by workers, seeding and eval."""
from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass

from .chunking import ChunkDraft, chunk_segments
from .parsers import article_segments, parse_document


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class EmbeddedChunk:
    draft: ChunkDraft
    embedding: list[float]


async def build_chunks(filename: str, data: bytes, embedder, *, legal_sections: bool = False) -> list[EmbeddedChunk]:
    segments = await asyncio.to_thread(parse_document, filename, data)
    if legal_sections:
        segments = article_segments(segments)
    drafts = chunk_segments(segments)
    if not drafts:
        raise ValueError("document contains no extractable text")
    vectors = await embedder.embed([d.content for d in drafts])
    return [EmbeddedChunk(d, v) for d, v in zip(drafts, vectors, strict=True)]
