"""Semantic answer cache, keyed on the evidence the caller was allowed to retrieve.

Retrieval (both enforcement layers + integrity check) runs on every request; the
cache only replaces the generation step. A stored draft is reused only when the
current request has:

  * the same tenant and role            - enforced in Postgres: auth.cache_lookup reads
                                          them from the request context, and the table's
                                          FORCE RLS policy only exposes that principal's rows
  * the same permissions_version         - config/permissions.yaml
  * the same embedding model and route   - generator + model chosen by the router
  * the same evidence fingerprint        - ordered retrieved chunk ids, each chunk's
                                          permissions_version and a hash of its content
  * a question at least `min_similarity` similar to the stored one (cosine)

So an answer is never served from evidence the caller did not just retrieve
themselves: a permission change, re-ingest, edited chunk or different top-k
result set gives a different fingerprint and a miss. The service re-runs the
citation check on every hit as well.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

import numpy as np
import psycopg
from psycopg.types.json import Jsonb

from app.answer.generators import Citation, Draft, Segment
from app.retrieval.retriever import RetrievedChunk


def evidence_fingerprint(chunks: list[RetrievedChunk]) -> str:
    """sha256 over the ORDERED evidence: citations refer to chunks by position."""
    items = [[c.chunk_id, c.permissions_version, hashlib.sha256(c.content.encode()).hexdigest()]
             for c in chunks]
    return hashlib.sha256(json.dumps(items, separators=(",", ":")).encode()).hexdigest()


def draft_to_json(d: Draft) -> dict:
    return {
        "answerable": d.answerable,
        "segments": [{"text": s.text,
                      "citations": [[c.chunk_index, c.start_block, c.end_block, c.cited_text] for c in s.citations]}
                     for s in d.segments],
        "generator": d.generator, "model": d.model, "reason": d.reason,
        "usage": d.usage, "stop_reason": d.stop_reason,
    }


def draft_from_json(j: dict) -> Draft:
    return Draft(
        answerable=bool(j["answerable"]),
        segments=[Segment(s["text"], [Citation(int(a), int(b), int(e), str(t)) for a, b, e, t in s["citations"]])
                  for s in j["segments"]],
        generator=j["generator"], model=j.get("model"), reason=j.get("reason"),
        usage=j.get("usage") or {}, stop_reason=j.get("stop_reason"),
    )


@dataclass
class CacheHit:
    cache_id: int
    draft: Draft
    similarity: float


class AnswerCache:
    def __init__(self, permissions_version: int, min_similarity: float = 0.95, ttl_seconds: int = 7 * 86400) -> None:
        if not 0.8 <= min_similarity <= 1.0:
            raise ValueError("cache min_similarity must be in [0.8, 1]")
        self.permissions_version = permissions_version
        self.min_similarity = min_similarity
        self.ttl_seconds = ttl_seconds

    def lookup(self, conn: psycopg.Connection, route: str, embedding_model: str, evidence: str,
               qvec: np.ndarray) -> CacheHit | None:
        """`conn` must be in a transaction that carries the request token (Retriever.as_principal)."""
        row = conn.execute(
            "SELECT cache_id, draft, similarity FROM auth.cache_lookup(%s, %s, %s, %s, %s, %s)",
            (self.permissions_version, embedding_model, route, evidence, qvec, self.min_similarity),
        ).fetchone()
        if row is None:
            return None
        return CacheHit(row[0], draft_from_json(row[1]), float(row[2]))

    def store(self, conn: psycopg.Connection, route: str, embedding_model: str, evidence: str,
              question: str, qvec: np.ndarray, draft: Draft) -> int:
        return conn.execute(
            "SELECT auth.cache_store(%s, %s, %s, %s, %s, %s, %s, %s)",
            (self.permissions_version, embedding_model, route, evidence, question, qvec,
             Jsonb(draft_to_json(draft)), self.ttl_seconds),
        ).fetchone()[0]
