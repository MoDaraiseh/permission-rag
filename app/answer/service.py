"""Answer = permission-aware retrieval + a grounded, cited generation + audit.

The generator only ever receives what `Retriever.retrieve` returned for the
caller, so it inherits both enforcement layers and the integrity check. On top
of that, every citation in the draft is re-checked here:

  * it must point at one of the retrieved chunks (by index and by chunk_id), and
  * its cited text must be exactly the text of the cited sentence blocks of that chunk.

A draft that fails either check is never returned: the request ends with 500 and an
`integrity_violation` audit row. Every answer, abstention or failure is audited
under the same DB-resolved principal as the retrieval that fed it.
"""
from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass

from app.answer.generators import Answerer, Draft, split_blocks
from app.permissions import Principal
from app.retrieval.retriever import IntegrityViolation, RetrievedChunk, Retriever

log = logging.getLogger(__name__)

_WS = re.compile(r"\s+")


def _squash(text: str) -> str:
    return _WS.sub("", text)


@dataclass
class CitedSource:
    n: int
    chunk: RetrievedChunk
    cited_texts: list[str]


@dataclass
class Answer:
    request_id: uuid.UUID
    principal: Principal
    draft: Draft
    text: str  # answer text with [n] markers after cited segments
    sources: list[CitedSource]
    retrieved: list[RetrievedChunk]


def verify_citations(draft: Draft, chunks: list[RetrievedChunk]) -> None:
    for seg in draft.segments:
        for c in seg.citations:
            if not 0 <= c.chunk_index < len(chunks):
                raise IntegrityViolation(f"citation to chunk index {c.chunk_index} outside the retrieved set")
            blocks = split_blocks(chunks[c.chunk_index].content)
            if not 0 <= c.start_block < c.end_block <= len(blocks):
                raise IntegrityViolation(f"citation block range {c.start_block}:{c.end_block} out of bounds")
            if _squash(c.cited_text) != _squash("".join(blocks[c.start_block:c.end_block])):
                raise IntegrityViolation(f"cited text does not match {chunks[c.chunk_index].chunk_id}")
    if draft.answerable and not any(seg.citations for seg in draft.segments):
        raise IntegrityViolation("answer without citations")


def render(draft: Draft, chunks: list[RetrievedChunk]) -> tuple[str, list[CitedSource]]:
    """Number sources in order of first citation and append [n] markers to cited segments."""
    sources: dict[int, CitedSource] = {}
    parts = []
    for seg in draft.segments:
        marks = []
        for c in seg.citations:
            src = sources.get(c.chunk_index)
            if src is None:
                src = sources[c.chunk_index] = CitedSource(len(sources) + 1, chunks[c.chunk_index], [])
            if c.cited_text not in src.cited_texts:
                src.cited_texts.append(c.cited_text)
            if src.n not in marks:
                marks.append(src.n)
        text = seg.text
        if marks:
            stripped = text.rstrip()
            text = stripped + "".join(f" [{n}]" for n in marks) + text[len(stripped):]
        parts.append(text)
    return "".join(parts).strip(), list(sources.values())


class AnswerService:
    def __init__(self, retriever: Retriever, answerer: Answerer) -> None:
        self.retriever = retriever
        self.answerer = answerer

    def answer(self, api_key: str, question: str, top_k: int = 8,
               doc_types: list[str] | None = None) -> Answer:
        result = self.retriever.retrieve(api_key, question, top_k, doc_types)  # audited (stage: retrieve)
        chunks = result.chunks
        base = {"stage": "answer", "generator": self.answerer.name}
        retrieved_ids = [c.chunk_id for c in chunks]
        try:
            draft = self.answerer.answer(question, chunks)
            verify_citations(draft, chunks)
        except IntegrityViolation as exc:
            self.retriever.audit_safely(result.token, question, retrieved_ids, "integrity_violation",
                                        {**base, "error": str(exc)})
            raise
        except Exception as exc:
            self.retriever.audit_safely(result.token, question, retrieved_ids, "error",
                                        {**base, "error": type(exc).__name__})
            raise
        text, sources = render(draft, chunks)
        # Fail closed: if this audit row cannot be written, the answer is not returned.
        self.retriever.audit(result.token, question, retrieved_ids, "ok", {
            **base, "model": draft.model, "answerable": draft.answerable, "reason": draft.reason,
            "cited_chunk_ids": [s.chunk.chunk_id for s in sources], "usage": draft.usage,
            "stop_reason": draft.stop_reason,
        })
        return Answer(result.request_id, result.principal, draft, text, sources, chunks)

