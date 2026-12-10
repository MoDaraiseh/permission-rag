"""Answer = permission-aware retrieval + a grounded, cited generation + audit.

The generator only ever receives what `Retriever.retrieve` returned for the
caller, so it inherits both enforcement layers and the integrity check. On top
of that, every citation in the draft is re-checked here:

  * it must point at one of the retrieved chunks (by index and by chunk_id), and
  * its cited text must be exactly the text of the cited sentence blocks of that chunk.

A draft that fails either check is never returned: the request ends with 500 and an
`integrity_violation` audit row. Every answer, abstention or failure is audited
under the same DB-resolved principal as the retrieval that fed it.

Milestone 3 adds, between retrieval and generation:
  * routing  - app.answer.router picks the model for this question and evidence;
  * caching  - app.answer.cache may replace the generation with a stored draft built
               from the identical evidence for the same tenant/role/permissions_version.
               Hits go through the same citation check and are audited like misses;
  * metrics  - one row per request in request_metrics (route, tokens, cost, latency,
               cache hit) for the cost / latency dashboard.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from app.answer.cache import AnswerCache, CacheHit, evidence_fingerprint
from app.answer.generators import Answerer, Draft, split_blocks
from app.answer.pricing import cost_usd
from app.answer.router import Route
from app.ingest.arabic import detect_lang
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
    route: Route | None = None
    cache_hit: bool = False
    latency_ms: float = 0.0
    lang: str = "en"  # language of the question, which the answer is written in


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
    def __init__(self, retriever: Retriever, answerer: Answerer, router=None,
                 cache: AnswerCache | None = None) -> None:
        self.retriever = retriever
        self.answerer = answerer
        self.router = router  # None: the answerer's own default model
        self.cache = cache

    def _route(self, question: str, chunks: list[RetrievedChunk]) -> Route:
        if self.router is None:
            return Route(getattr(self.answerer, "model", None) or self.answerer.name, "default", "fixed", {})
        return self.router.route(question, chunks)

    def _route_key(self, route: Route, lang: str) -> str:
        """Cache namespace: a draft is only reused for the same generator, requested model and
        answer language (an Arabic and an English question can be near-identical in embedding
        space and retrieve the same evidence, but must not share an answer)."""
        return f"{self.answerer.name}:{route.model}:{lang}"

    def answer(self, api_key: str, question: str, top_k: int = 8,
               doc_types: list[str] | None = None) -> Answer:
        t0 = time.perf_counter()
        result = self.retriever.retrieve(api_key, question, top_k, doc_types)  # audited (stage: retrieve)
        chunks = result.chunks
        lang = detect_lang(question)
        route = self._route(question, chunks)
        route_info = {"model": route.model, "rule": route.rule, "tier": route.tier}
        base = {"stage": "answer", "generator": self.answerer.name, "route": route_info, "lang": lang}
        metrics = {"endpoint": "answer", "generator": self.answerer.name, "route_rule": route.rule,
                   "model": route.model, "retrieval_ms": round(result.retrieval_ms, 1)}
        retrieved_ids = [c.chunk_id for c in chunks]
        hit: CacheHit | None = None
        gen_ms = 0.0
        try:
            evidence = self._evidence(chunks)
            if evidence is not None:
                hit = self._lookup(result, self._route_key(route, lang), evidence)
            if hit is not None:
                draft = hit.draft
            else:
                tg = time.perf_counter()
                draft = self.answerer.answer(question, chunks, model=route.model)
                gen_ms = (time.perf_counter() - tg) * 1000
            # Hits are re-checked too: a stored draft must still match the evidence exactly.
            verify_citations(draft, chunks)
        except IntegrityViolation as exc:
            self.retriever.audit_safely(result.token, question, retrieved_ids, "integrity_violation",
                                        {**base, "cache_hit": hit is not None, "error": str(exc)})
            self._record_safely(result, t0, {**metrics, "outcome": "integrity_violation",
                                             "cache_hit": hit is not None})
            raise
        except Exception as exc:
            self.retriever.audit_safely(result.token, question, retrieved_ids, "error",
                                        {**base, "cache_hit": hit is not None, "error": type(exc).__name__})
            self._record_safely(result, t0, {**metrics, "outcome": "error", "generation_ms": round(gen_ms, 1)})
            raise
        if hit is None and evidence is not None:
            self._store(result, self._route_key(route, lang), evidence, question, draft)
        text, sources = render(draft, chunks)
        usage = {} if hit is not None else draft.usage  # a hit spends no tokens
        # Fail closed: if this audit row cannot be written, the answer is not returned.
        self.retriever.audit(result.token, question, retrieved_ids, "ok", {
            **base, "model": draft.model, "answerable": draft.answerable, "reason": draft.reason,
            "cited_chunk_ids": [s.chunk.chunk_id for s in sources], "usage": usage,
            "stop_reason": draft.stop_reason, "cache_hit": hit is not None,
            **({"cache_id": hit.cache_id, "cache_similarity": round(hit.similarity, 4)} if hit else {}),
        })
        served = draft.model if hit is None else None
        latency_ms = self._record_safely(result, t0, {
            **metrics, "outcome": "ok", "cache_hit": hit is not None, "answerable": draft.answerable,
            "model": draft.model or route.model, "generation_ms": round(gen_ms, 1),
            "input_tokens": usage.get("input_tokens", 0), "output_tokens": usage.get("output_tokens", 0),
            "cache_read_tokens": usage.get("cache_read_input_tokens", 0),
            "cache_write_tokens": usage.get("cache_creation_input_tokens", 0),
            "cost_usd": round(cost_usd(served, usage), 6),
        })
        if hit is not None:
            draft = Draft(draft.answerable, draft.segments, draft.generator, draft.model, draft.reason,
                          {}, draft.stop_reason)
        return Answer(result.request_id, result.principal, draft, text, sources, chunks, route,
                      hit is not None, latency_ms, lang)

    # ------------------------------------------------------------- cache
    def _evidence(self, chunks: list[RetrievedChunk]) -> str | None:
        # Nothing to cache without evidence: the answerer abstains without a model call.
        return evidence_fingerprint(chunks) if self.cache is not None and chunks else None

    def _lookup(self, result, route_key: str, evidence: str) -> CacheHit | None:
        """A failed lookup is a miss: it can only cost a model call, never expose anything."""
        try:
            with self.retriever.as_principal(result.token) as conn:
                return self.cache.lookup(conn, route_key, result.embedding_model, evidence, result.qvec)
        except Exception:
            log.exception("answer cache lookup failed; treating as a miss")
            return None

    def _store(self, result, route_key: str, evidence: str, question: str, draft: Draft) -> None:
        try:
            with self.retriever.as_principal(result.token) as conn:
                self.cache.store(conn, route_key, result.embedding_model, evidence, question, result.qvec, draft)
        except Exception:
            log.exception("answer cache store failed; answer is returned uncached")

    # ------------------------------------------------------------- metrics
    def _record_safely(self, result, t0: float, m: dict) -> float:
        """Metrics are best-effort (the audit log is the record of truth); returns total latency."""
        latency_ms = (time.perf_counter() - t0) * 1000
        try:
            with self.retriever.pool.connection() as conn, conn.transaction():
                conn.execute("SELECT auth.record_metrics(%s, %s)",
                             (result.token, Jsonb({**m, "latency_ms": round(latency_ms, 1)})))
        except Exception:
            log.exception("could not record request metrics")
        return latency_ms
