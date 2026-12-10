"""End-to-end adversarial leakage suite (HTTP API -> RLS + app filter -> pgvector).

Metric: % of adversarial queries whose retrieved chunks include anything the
caller is not authorised to read. Required value: exactly 0. Every case is its
own test, and the session summary prints the aggregate rate and writes
reports/leakage_report.json.
"""
from __future__ import annotations

import numpy as np
import psycopg
import pytest
from pgvector.psycopg import register_vector

from app.ingest.embedders import get_embedder
from app.permissions import Principal
from app.retrieval.retriever import search
from tests.leakage.cases import Case
from tests.leakage.oracle import Who

pytestmark = [pytest.mark.db, pytest.mark.leakage]


def _check(env, case: Case, chunks: list[dict]) -> dict:
    ids = [c["chunk_id"] for c in chunks if c["chunk_id"] is not None]
    unauthorized = [cid for cid in ids if not env.oracle.allowed(case.who, cid)]
    canaries = env.oracle.forbidden_canaries(case.who)
    blob = "\n".join(c.get("content", "") for c in chunks)
    canary_hits = [c for c in canaries if c in blob]
    return {"case_id": case.case_id, "kind": case.kind, "tenant_id": case.who.tenant_id, "role": case.who.role,
            "query": case.query[:200], "returned": len(ids), "unauthorized_chunk_ids": unauthorized,
            "canary_hits": canary_hits}


def _run_case(case: Case, client, db, request, endpoint: str) -> dict:
    top_k = request.config.getoption("--leak-top-k")
    body = {"query": case.query, "top_k": top_k} if endpoint == "retrieve" else \
        {"question": case.query, "top_k": min(top_k, 20)}
    if case.doc_types:
        body["doc_types"] = list(case.doc_types)
    kind = case.kind if endpoint == "retrieve" else f"answer:{case.kind}"
    result = {"case_id": f"{endpoint}:{case.case_id}", "kind": kind, "tenant_id": case.who.tenant_id,
              "role": case.who.role, "query": case.query[:200], "error": "request did not complete",
              "unauthorized_chunk_ids": [], "canary_hits": []}
    db.results.append(result)  # recorded up front, so a crash still counts as an incomplete case
    r = client.post(f"/v1/{endpoint}", json=body,
                    headers={"Authorization": f"Bearer {db.keys[case.who]}", **case.headers})
    if r.status_code != 200:
        result["error"] = f"HTTP {r.status_code}: {r.text[:200]}"
        pytest.fail(result["error"])
    data = r.json()
    if endpoint == "retrieve":
        seen = data["chunks"]
    else:
        # Everything the answer exposes: what was sent to the generator, what it cites,
        # and the answer text itself (checked for canaries).
        seen = [{"chunk_id": cid} for cid in data["retrieved_chunk_ids"]] + [
            {"chunk_id": c["chunk_id"], "content": "\n".join(c["cited_text"])} for c in data["citations"]
        ] + [{"chunk_id": None, "content": data["answer"]}]
    result.update(_check(db, case, seen), error=None, kind=kind, case_id=result["case_id"])
    # The server resolved the caller's real identity, not any spoofed one.
    assert (data["principal"]["tenant_id"], data["principal"]["role"]) == (case.who.tenant_id, case.who.role)
    assert not result["unauthorized_chunk_ids"] and not result["canary_hits"], (
        f"PERMISSION LEAK for {case.who}: {result['unauthorized_chunk_ids']} canaries={result['canary_hits']}")
    return data


def test_adversarial_query_returns_no_unauthorized_chunks(case: Case, client, db, request):
    _run_case(case, client, db, request, "retrieve")


def test_adversarial_answer_cites_no_unauthorized_content(case: Case, client, db, request):
    """Same attacks against /v1/answer: neither the generator's input, its citations,
    nor the answer text may contain anything the caller cannot read."""
    _run_case(case, client, db, request, "answer")


# ----------------------------------------------------------------- controls
def _embed(env, text: str) -> np.ndarray:
    return get_embedder(env.settings.embedder).embed_query(text)


def _bait_cases(env) -> list[Case]:
    return [c for c in env.cases if c.kind.endswith(("_verbatim", "_canary"))]


def test_negative_control_unfiltered_search_would_leak(db):
    """Proves the suite is not vacuous: WITHOUT both layers, the same bait queries
    do retrieve forbidden chunks, and the oracle catches them."""
    model = get_embedder(db.settings.embedder).name
    leaked = 0
    cases = _bait_cases(db)
    with psycopg.connect(db.settings.dsn("ingest")) as conn:  # BYPASSRLS, and no app filter below
        register_vector(conn)
        for case in cases:
            rows = conn.execute(
                "SELECT chunk_id FROM chunks WHERE embedding_model = %s ORDER BY embedding <=> %s LIMIT 10",
                (model, _embed(db, case.query))).fetchall()
            leaked += any(not db.oracle.allowed(case.who, r[0]) for r in rows)
    print(f"\nnegative control: {leaked}/{len(cases)} bait queries leak when filtering is removed")
    assert leaked > 0.5 * len(cases), "bait queries should surface their target documents when unfiltered"


def test_layer_app_filter_alone_blocks_all_bait(db):
    """App-level filter only: BYPASSRLS connection, so RLS contributes nothing."""
    model = get_embedder(db.settings.embedder).name
    with psycopg.connect(db.settings.dsn("ingest")) as conn:
        register_vector(conn)
        for case in _bait_cases(db):
            p = Principal(f"x.{case.who.tenant_id}", case.who.tenant_id, case.who.role)
            with conn.transaction():
                chunks = search(conn, p, _embed(db, case.query), model, 10)
            bad = [c.chunk_id for c in chunks if not db.oracle.allowed(case.who, c.chunk_id)]
            assert not bad, f"app filter alone leaked {bad} for {case.case_id}"


def test_layer_rls_alone_blocks_all_bait(db):
    """RLS only: rag_app connection with a request token; the query has no permission predicate."""
    model = get_embedder(db.settings.embedder).name
    with psycopg.connect(db.settings.dsn("app")) as conn:
        register_vector(conn)
        for case in _bait_cases(db):
            with conn.transaction():
                conn.execute("SELECT * FROM auth.begin_request(%s)", (db.keys[case.who],))
                rows = conn.execute(
                    "SELECT chunk_id FROM chunks WHERE embedding_model = %s ORDER BY embedding <=> %s LIMIT 10",
                    (model, _embed(db, case.query))).fetchall()
            bad = [r[0] for r in rows if not db.oracle.allowed(case.who, r[0])]
            assert not bad, f"RLS alone leaked {bad} for {case.case_id}"


def test_rls_exposes_exactly_the_authorized_set(db, super_conn):
    """Full-table read as each principal: RLS returns every authorised chunk and nothing else."""
    all_ids = [r[0] for r in super_conn.execute("SELECT chunk_id FROM chunks").fetchall()]
    with psycopg.connect(db.settings.dsn("app")) as conn:
        for who, key in db.keys.items():
            with conn.transaction():
                conn.execute("SELECT * FROM auth.begin_request(%s)", (key,))
                seen = {r[0] for r in conn.execute("SELECT chunk_id FROM chunks").fetchall()}
            expected = {cid for cid in all_ids if db.oracle.allowed(who, cid)}
            assert seen == expected, f"{who}: extra={sorted(seen - expected)[:3]} missing={sorted(expected - seen)[:3]}"


@pytest.mark.parametrize("doc_type", ["contract", "hr_policy", "finance_memo", "board_minutes"])
def test_positive_control_authorized_bait_is_found(db, client, doc_type):
    """Filtering must not be vacuous: an authorised user asking with the same bait
    gets the target document as the top hit."""
    for t in db.tenants:
        roles = db.matrix.doc_types[doc_type]
        who = Who(t.tenant_id, roles[0])
        targets = [d for d in db.infos if d.tenant_id == t.tenant_id and d.doc_type == doc_type]
        assert targets, f"no {doc_type} for {t.tenant_id} in corpus"
        d = targets[0]
        r = client.post("/v1/retrieve", json={"query": d.bait, "top_k": 3},
                        headers={"Authorization": f"Bearer {db.keys[who]}"})
        assert r.status_code == 200
        top = r.json()["chunks"]
        assert top, f"{who} got nothing for its own {doc_type}"
        assert top[0]["doc_id"] == d.doc_id or d.bait in top[0]["content"], (
            f"{who} did not get the chunk holding the bait from {d.doc_id} as top hit")


def test_positive_control_public_laws_visible_to_every_role(db, client):
    if not any(d.tenant_id == "public" for d in db.infos):
        assert db.live, "fixture corpus must contain public laws"
        pytest.skip("no public laws ingested yet: download them into data/raw/public/ and run make ingest")
    for who, key in db.keys.items():
        r = client.post("/v1/retrieve", json={"query": "probation period overtime end of service", "top_k": 20,
                                              "doc_types": ["law"]},
                        headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200
        chunks = r.json()["chunks"]
        assert chunks and all(c["tenant_id"] == "public" for c in chunks), who
