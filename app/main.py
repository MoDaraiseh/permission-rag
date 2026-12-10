"""FastAPI entrypoint.

Identity comes only from the bearer API key, resolved inside Postgres. The
request body cannot carry tenant_id or role (extra fields are rejected), and
headers such as X-Tenant-Id are ignored.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pgvector.psycopg import register_vector
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field

from app.answer.cache import AnswerCache
from app.answer.generators import chunk_title, get_answerer
from app.answer.router import get_router
from app.answer.service import AnswerService
from app.config import get_settings
from app.ingest.embedders import get_embedder
from app.permissions import load_matrix
from app.retrieval.retriever import AuthenticationError, IntegrityViolation, Retriever

log = logging.getLogger("permission_rag")

NO_ANSWER = {
    "en": "The documents you have access to do not answer this question.",
    "ar": "لا تتضمن المستندات المتاحة لك إجابة عن هذا السؤال.",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    pool = ConnectionPool(s.dsn("app"), min_size=1, max_size=10, configure=register_vector,
                          check=ConnectionPool.check_connection, open=True)
    app.state.retriever = Retriever(pool, get_embedder(s.embedder))
    # Routing only applies to a generator with models to choose between.
    router = get_router(s.router, s.claude_model, s.route_simple_model, s.route_complex_model) \
        if s.answer_generator == "claude" else None
    cache = AnswerCache(load_matrix(s.permissions_file).version, s.cache_min_similarity, s.cache_ttl_seconds) \
        if s.answer_cache else None
    app.state.answers = AnswerService(app.state.retriever, get_answerer(s.answer_generator, s.claude_model),
                                      router, cache)
    try:
        yield
    finally:
        pool.close()


app = FastAPI(title="permission-rag", version="0.4.0", lifespan=lifespan)
bearer = HTTPBearer(auto_error=False)


def api_key(creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> str:
    if creds is None or not creds.credentials:
        raise HTTPException(401, "missing bearer API key", headers={"WWW-Authenticate": "Bearer"})
    return creds.credentials


class RetrieveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # no tenant_id / role smuggling via the body

    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=8, ge=1, le=50)
    doc_types: list[str] | None = Field(default=None, max_length=10)


class PrincipalOut(BaseModel):
    user_id: str
    tenant_id: str
    role: str


class ChunkOut(BaseModel):
    chunk_id: str
    doc_id: str
    tenant_id: str
    source: str
    doc_type: str
    synthetic: bool
    article_no: str | None
    section_ref: str | None
    score: float
    content: str
    title: str | None = None
    lang: str = "en"


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=8, ge=1, le=20)
    doc_types: list[str] | None = Field(default=None, max_length=10)


class CitationOut(BaseModel):
    n: int
    chunk_id: str
    doc_id: str
    title: str
    doc_type: str
    source: str
    synthetic: bool
    article_no: str | None
    section_ref: str | None
    lang: str
    cited_text: list[str]


class RouteOut(BaseModel):
    model: str | None
    rule: str
    tier: str


class AnswerResponse(BaseModel):
    request_id: str
    principal: PrincipalOut
    answerable: bool
    lang: str
    answer: str
    citations: list[CitationOut]
    abstain_reason: str | None
    generator: str
    model: str | None
    stop_reason: str | None
    usage: dict
    route: RouteOut
    cache_hit: bool
    retrieved_chunk_ids: list[str]


class RetrieveResponse(BaseModel):
    request_id: str
    principal: PrincipalOut
    chunks: list[ChunkOut]


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/v1/me", response_model=PrincipalOut)
def me(request: Request, key: Annotated[str, Depends(api_key)]) -> PrincipalOut:
    try:
        p = request.app.state.retriever.whoami(key)
    except AuthenticationError:
        raise HTTPException(401, "invalid API key", headers={"WWW-Authenticate": "Bearer"}) from None
    return PrincipalOut(user_id=p.user_id, tenant_id=p.tenant_id, role=p.role)


@app.post("/v1/retrieve", response_model=RetrieveResponse)
def retrieve(body: RetrieveRequest, request: Request, key: Annotated[str, Depends(api_key)]) -> RetrieveResponse:
    try:
        result = request.app.state.retriever.retrieve(key, body.query, body.top_k, body.doc_types)
    except AuthenticationError:
        raise HTTPException(401, "invalid API key", headers={"WWW-Authenticate": "Bearer"}) from None
    except IntegrityViolation:
        log.critical("retrieval integrity violation; request aborted")
        raise HTTPException(500, "retrieval integrity check failed; no results returned") from None
    p = result.principal
    return RetrieveResponse(
        request_id=str(result.request_id),
        principal=PrincipalOut(user_id=p.user_id, tenant_id=p.tenant_id, role=p.role),
        chunks=[ChunkOut(chunk_id=c.chunk_id, doc_id=c.doc_id, tenant_id=c.tenant_id, source=c.source,
                         doc_type=c.doc_type, synthetic=c.synthetic, article_no=c.article_no,
                         section_ref=c.section_ref, score=c.score, content=c.content,
                         title=(c.metadata or {}).get("title"), lang=c.lang)
                for c in result.chunks],
    )


@app.post("/v1/answer", response_model=AnswerResponse)
def answer(body: AnswerRequest, request: Request, key: Annotated[str, Depends(api_key)]) -> AnswerResponse:
    try:
        a = request.app.state.answers.answer(key, body.question, body.top_k, body.doc_types)
    except AuthenticationError:
        raise HTTPException(401, "invalid API key", headers={"WWW-Authenticate": "Bearer"}) from None
    except IntegrityViolation:
        log.critical("answer integrity violation; request aborted")
        raise HTTPException(500, "answer integrity check failed; nothing returned") from None
    except Exception:
        log.exception("answer generation failed")
        raise HTTPException(502, "answer generation failed") from None
    p, d = a.principal, a.draft
    return AnswerResponse(
        request_id=str(a.request_id),
        principal=PrincipalOut(user_id=p.user_id, tenant_id=p.tenant_id, role=p.role),
        answerable=d.answerable,
        lang=a.lang,
        answer=a.text if d.answerable else NO_ANSWER.get(a.lang, NO_ANSWER["en"]),
        citations=[CitationOut(n=s.n, chunk_id=s.chunk.chunk_id, doc_id=s.chunk.doc_id, title=chunk_title(s.chunk),
                               doc_type=s.chunk.doc_type, source=s.chunk.source, synthetic=s.chunk.synthetic,
                               article_no=s.chunk.article_no, section_ref=s.chunk.section_ref,
                               lang=s.chunk.lang, cited_text=s.cited_texts)
                   for s in a.sources],
        abstain_reason=d.reason,
        generator=d.generator,
        model=d.model,
        stop_reason=d.stop_reason,
        usage=d.usage,
        route=RouteOut(model=a.route.model, rule=a.route.rule, tier=a.route.tier),
        cache_hit=a.cache_hit,
        retrieved_chunk_ids=[c.chunk_id for c in a.retrieved],
    )
