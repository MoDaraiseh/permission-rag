"""Permission-aware retrieval.

Every search runs with BOTH enforcement layers:
  1. RLS - the connection is rag_app and the transaction carries the request
     token, so Postgres only exposes rows the principal may read.
  2. App filter - the same predicate is written into the SQL WHERE clause,
     parameterised with the principal that Postgres authenticated.
Then a post-query integrity check re-validates every row in Python. Any
violation aborts the request: no chunks are returned and the event is audited.

Filtering happens before ranking/LIMIT, so unauthorised rows never compete for
top-k slots and never leave the database.
"""
from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

import numpy as np
import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.ingest.embedders import Embedder
from app.permissions import PUBLIC_TENANT, Principal, is_authorized

log = logging.getLogger(__name__)


class AuthenticationError(Exception):
    pass


class IntegrityViolation(Exception):
    """A row that fails the authorisation predicate reached the application."""


@dataclass
class RetrievedChunk:
    chunk_id: str
    doc_id: str
    tenant_id: str
    allowed_roles: list[str]
    source: str
    doc_type: str
    synthetic: bool
    article_no: str | None
    section_ref: str | None
    content: str
    score: float
    metadata: dict = field(default_factory=dict)
    permissions_version: int | None = None
    lang: str = "en"


@dataclass
class RetrievalResult:
    request_id: uuid.UUID
    principal: Principal
    chunks: list[RetrievedChunk]
    # Secret request token: lets later stages of the same request (answer generation)
    # write audit rows under the DB-resolved principal. Never sent to clients.
    token: uuid.UUID | None = field(repr=False, default=None)
    # Query embedding, reused by the semantic answer cache (no second embedding call).
    qvec: np.ndarray | None = field(repr=False, default=None)
    embedding_model: str | None = None
    retrieval_ms: float = 0.0


# The app-level filter. Mirrors the RLS policy in db/migrations/001_schema.sql
# and app.permissions.is_authorized.
APP_FILTER = "(tenant_id = %(public)s OR tenant_id = %(tenant_id)s) AND %(role)s = ANY(allowed_roles)"

# Built once from constants (no user input is ever formatted into SQL).
SEARCH_SQL = f"""
SELECT chunk_id, doc_id, tenant_id, allowed_roles, source, doc_type, synthetic,
       article_no, section_ref, content, 1 - (embedding <=> %(qvec)s) AS score, metadata,
       permissions_version, lang
  FROM chunks
 WHERE {APP_FILTER}
   AND embedding_model = %(model)s
   AND (%(doc_types)s::text[] IS NULL OR doc_type = ANY(%(doc_types)s::text[]))
 ORDER BY embedding <=> %(qvec)s
 LIMIT %(k)s
"""  # noqa: S608


def search(conn: psycopg.Connection, principal: Principal, qvec: np.ndarray, model: str, k: int,
           doc_types: list[str] | None = None) -> list[RetrievedChunk]:
    """Run the filtered vector search on `conn` (caller owns the transaction)."""
    with conn.cursor() as cur:
        # Keep scanning the HNSW graph until k rows pass the filters (pgvector >= 0.8),
        # so restrictive permissions do not silently shrink results.
        cur.execute("SET LOCAL hnsw.iterative_scan = strict_order")
        cur.execute("SET LOCAL hnsw.ef_search = 100")
        cur.execute(SEARCH_SQL, {
            "public": PUBLIC_TENANT, "tenant_id": principal.tenant_id, "role": principal.role,
            "qvec": qvec, "model": model, "k": k, "doc_types": doc_types,
        })
        return [RetrievedChunk(*row[:10], score=float(row[10]), metadata=row[11], permissions_version=row[12],
                               lang=row[13])
                for row in cur.fetchall()]


def verify(principal: Principal, chunks: list[RetrievedChunk], doc_types: list[str] | None = None) -> None:
    bad = [c.chunk_id for c in chunks
           if not is_authorized(principal, c.tenant_id, c.allowed_roles)
           or c.tenant_id not in (PUBLIC_TENANT, principal.tenant_id)
           or (doc_types is not None and c.doc_type not in doc_types)]
    if bad:
        raise IntegrityViolation(f"{len(bad)} unauthorised chunk(s) for {principal}: {bad[:5]}")


class Retriever:
    def __init__(self, pool: ConnectionPool, embedder: Embedder) -> None:
        self.pool = pool
        self.embedder = embedder

    def authenticate(self, conn: psycopg.Connection, api_key: str) -> tuple[uuid.UUID, uuid.UUID, Principal]:
        try:
            with conn.transaction():
                row = conn.execute("SELECT * FROM auth.begin_request(%s)", (api_key,)).fetchone()
        except psycopg.errors.InvalidAuthorizationSpecification as exc:
            raise AuthenticationError("invalid credentials") from exc
        token, request_id, user_id, tenant_id, role = row
        return token, request_id, Principal(user_id, tenant_id, role)

    def whoami(self, api_key: str) -> Principal:
        with self.pool.connection() as conn:
            return self.authenticate(conn, api_key)[2]

    def retrieve(self, api_key: str, query: str, top_k: int = 8,
                 doc_types: list[str] | None = None) -> RetrievalResult:
        t0 = time.perf_counter()
        with self.pool.connection() as conn:
            # Authenticate first: an invalid key must not cost an embedding.
            token, request_id, principal = self.authenticate(conn, api_key)
            try:
                qvec = self.embedder.embed_query(query)
                with conn.transaction():
                    conn.execute("SELECT set_config('app.request_token', %s, true)", (str(token),))
                    chunks = search(conn, principal, qvec, self.embedder.name, top_k, doc_types)
                    verify(principal, chunks, doc_types)
                    self._audit(conn, token, query, [c.chunk_id for c in chunks], "ok",
                                {"stage": "retrieve", "top_k": top_k, "doc_types": doc_types,
                                 "model": self.embedder.name})
            except IntegrityViolation as exc:
                self._audit_failure(conn, token, query, "integrity_violation", {"error": str(exc)})
                raise
            except Exception as exc:
                self._audit_failure(conn, token, query, "error", {"error": type(exc).__name__})
                raise
        return RetrievalResult(request_id, principal, chunks, token, qvec, self.embedder.name,
                               (time.perf_counter() - t0) * 1000)

    @contextmanager
    def as_principal(self, token: uuid.UUID) -> Iterator[psycopg.Connection]:
        """A transaction that runs as the request's DB-resolved principal (RLS + auth.* functions)."""
        with self.pool.connection() as conn, conn.transaction():
            conn.execute("SELECT set_config('app.request_token', %s, true)", (str(token),))
            yield conn

    def audit(self, token: uuid.UUID, query: str, chunk_ids: list[str], outcome: str, detail: dict) -> None:
        """Write an audit row for a later stage of a request; raises if it cannot be written."""
        with self.pool.connection() as conn, conn.transaction():
            self._audit(conn, token, query, chunk_ids, outcome, detail)

    def audit_safely(self, token: uuid.UUID, query: str, chunk_ids: list[str], outcome: str,
                     detail: dict) -> None:
        """Audit a failure without masking the original error."""
        try:
            self.audit(token, query, chunk_ids, outcome, detail)
        except Exception:
            log.exception("could not write %s audit row", outcome)

    @staticmethod
    def _audit(conn: psycopg.Connection, token: uuid.UUID, query: str, chunk_ids: list[str],
               outcome: str, detail: dict) -> None:
        conn.execute("SELECT auth.write_audit(%s, %s, %s, %s, %s)",
                     (token, query, chunk_ids, outcome, Jsonb(detail)))

    def _audit_failure(self, conn: psycopg.Connection, token: uuid.UUID, query: str,
                       outcome: str, detail: dict) -> None:
        """Audit a failed request in its own transaction; never mask the original error."""
        try:
            with conn.transaction():
                self._audit(conn, token, query, [], outcome, detail)
        except Exception:
            log.exception("could not write %s audit row", outcome)
