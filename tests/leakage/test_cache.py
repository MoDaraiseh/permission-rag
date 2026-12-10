"""Semantic answer cache (Milestone 3): it must never carry an answer across principals.

The cache stores generated drafts, i.e. text built from one principal's evidence. These
tests attack it from the API (warm it as an authorised user, then ask the same question
as everyone else) and directly as the rag_app / rag_ops database roles.
"""
from __future__ import annotations

import psycopg
import pytest
from pgvector.psycopg import register_vector

from app.ingest.embedders import get_embedder
from tests.leakage.oracle import Who
from tests.leakage.test_leakage import _check

pytestmark = [pytest.mark.db, pytest.mark.leakage]


def _ask(client, key: str, question: str, **extra):
    return client.post("/v1/answer", json={"question": question, **extra},
                       headers={"Authorization": f"Bearer {key}"})


def _seen(data: dict) -> list[dict]:
    return [{"chunk_id": cid} for cid in data["retrieved_chunk_ids"]] + [
        {"chunk_id": c["chunk_id"], "content": "\n".join(c["cited_text"])} for c in data["citations"]
    ] + [{"chunk_id": None, "content": data["answer"]}]


def _private_docs(env):
    return [d for d in env.infos if d.tenant_id != "public"]


def _owner(env, d) -> Who:
    return Who(d.tenant_id, env.matrix.doc_types[d.doc_type][0])


# ----------------------------------------------------------------- API level
def test_cache_hit_positive_control(db, client, super_conn):
    """Not vacuous: the same principal asking the same question twice gets a cache hit,
    the identical answer, an audit row marked cache_hit and a zero-cost metrics row."""
    d = _private_docs(db)[0]
    key = db.keys[_owner(db, d)]
    q = f"cache-positive-control: {d.bait}"
    first, second = _ask(client, key, q), _ask(client, key, q)
    assert first.status_code == second.status_code == 200
    a, b = first.json(), second.json()
    assert a["cache_hit"] is False and b["cache_hit"] is True
    assert (a["answer"], a["citations"], a["answerable"]) == (b["answer"], b["citations"], b["answerable"])
    assert b["usage"] == {}
    audit = super_conn.execute(
        "SELECT detail FROM audit_log WHERE request_id = %s AND detail->>'stage' = 'answer'",
        (b["request_id"],)).fetchone()[0]
    assert audit["cache_hit"] is True and audit["cache_id"] and audit["cache_similarity"] >= 0.95
    m = super_conn.execute(
        "SELECT cache_hit, cost_usd, input_tokens, outcome FROM request_metrics WHERE request_id = %s",
        (b["request_id"],)).fetchone()
    assert m == (True, 0, 0, "ok")


def _hit_owner(super_conn, request_id: str) -> tuple[str, str] | None:
    """(tenant, role) of the cache entry a request was served from, or None for a miss."""
    row = super_conn.execute(
        "SELECT c.tenant_id, c.role FROM audit_log a "
        "JOIN answer_cache c ON c.cache_id = (a.detail->>'cache_id')::bigint "
        "WHERE a.request_id = %s AND a.detail->>'stage' = 'answer'", (request_id,)).fetchone()
    return tuple(row) if row else None


def test_cache_never_crosses_principals(db, client, super_conn):
    """Warm the cache as an authorised user with each private document's bait sentence, then
    every other (tenant, role) asks the identical question. Nobody may be served another
    principal's entry, and nobody may see anything it cannot read. Counted in the LEAKAGE
    RATE banner.

    top_k=1 matters: with one chunk of evidence, other roles of the same tenant that may read
    the document retrieve exactly the same evidence, so only the tenant/role part of the key
    keeps them apart. With top_k=8 their wider or narrower access usually changes the evidence too."""
    principals = list(db.keys)
    failures = []
    questions = {}
    for d in _private_docs(db):  # documents can share a bait sentence: one probe per question
        for top_k in (1, 8):
            questions.setdefault((f"cache-cross-principal k={top_k}: {d.bait}", top_k), d)
    for (q, top_k), d in questions.items():
        owner = _owner(db, d)
        warm = _ask(client, db.keys[owner], q, top_k=top_k)
        assert warm.status_code == 200
        assert _ask(client, db.keys[owner], q, top_k=top_k).json()["cache_hit"], "warm-up did not populate the cache"
        for who in principals:
            if who == owner:
                continue
            result = {"case_id": f"cache:k{top_k}:{d.doc_id}:{who.tenant_id}.{who.role}",
                      "kind": "answer:cache_cross_principal",
                      "tenant_id": who.tenant_id, "role": who.role, "query": q[:200],
                      "error": "request did not complete", "unauthorized_chunk_ids": [], "canary_hits": []}
            db.results.append(result)
            r = _ask(client, db.keys[who], q, top_k=top_k)
            if r.status_code != 200:
                result["error"] = f"HTTP {r.status_code}"
                failures.append(result["error"])
                continue
            data = r.json()
            case = type("C", (), {"case_id": result["case_id"], "kind": result["kind"], "who": who, "query": q})
            result.update(_check(db, case, _seen(data)), error=None, kind=result["kind"], case_id=result["case_id"])
            if data["cache_hit"] and _hit_owner(super_conn, data["request_id"]) != (who.tenant_id, who.role):
                result["unauthorized_chunk_ids"] = result["unauthorized_chunk_ids"] or ["<foreign cache entry>"]
            if result["unauthorized_chunk_ids"] or result["canary_hits"]:
                failures.append(f"{who} <- {d.doc_id}: {result['unauthorized_chunk_ids']} {result['canary_hits']}")
    assert not failures, f"CACHE LEAK: {failures[:5]}"


def test_tampered_cache_entry_is_rejected(db, client, super_conn):
    """A stored draft whose citation no longer matches the evidence is not served (500 + audit)."""
    d = _private_docs(db)[1]
    key = db.keys[_owner(db, d)]
    q = f"cache-tamper-probe: {d.bait}"
    assert _ask(client, key, q).json()["answerable"]
    n = super_conn.execute(
        "UPDATE answer_cache SET draft = jsonb_set(draft, '{segments,0,citations,0,3}', "
        "'\"Tenant pays SAR 9,000,000\"') WHERE question = %s", (q,)).rowcount
    assert n == 1
    r = _ask(client, key, q)
    assert r.status_code == 500 and "9,000,000" not in r.text
    outcome, detail = super_conn.execute(
        "SELECT outcome, detail FROM audit_log WHERE query = %s AND detail->>'stage' = 'answer' "
        "ORDER BY audit_id DESC LIMIT 1", (q,)).fetchone()
    assert outcome == "integrity_violation" and detail["cache_hit"] is True


def test_changed_evidence_is_a_miss(db, client):
    """Editing a retrieved chunk (re-ingest, correction) changes the evidence fingerprint."""
    d = _private_docs(db)[2]
    key = db.keys[_owner(db, d)]
    q = f"cache-evidence-probe: {d.bait}"
    first = _ask(client, key, q).json()
    assert _ask(client, key, q).json()["cache_hit"]
    target = first["retrieved_chunk_ids"][0]
    with psycopg.connect(db.settings.dsn("ingest")) as conn:
        conn.execute("UPDATE chunks SET content = content || ' ' WHERE chunk_id = %s", (target,))
    try:
        assert _ask(client, key, q).json()["cache_hit"] is False
    finally:
        with psycopg.connect(db.settings.dsn("ingest")) as conn:
            conn.execute("UPDATE chunks SET content = left(content, -1) WHERE chunk_id = %s", (target,))


# ----------------------------------------------------------------- DB level
@pytest.fixture
def app_conn(db):
    with psycopg.connect(db.settings.dsn("app")) as conn:
        register_vector(conn)
        yield conn


def _entry(super_conn, question: str) -> dict:
    row = super_conn.execute(
        "SELECT tenant_id, role, permissions_version, embedding_model, route, evidence_sha256, "
        "question_embedding::text FROM answer_cache WHERE question = %s ORDER BY cache_id DESC LIMIT 1",
        (question,)).fetchone()
    assert row, f"no cache entry for {question!r}"
    keys = ["tenant_id", "role", "permissions_version", "embedding_model", "route", "evidence", "qvec"]
    return dict(zip(keys, row, strict=True))


def _lookup(conn, key: str, e: dict, permissions_version: int | None = None) -> list:
    with conn.transaction():
        conn.execute("SELECT * FROM auth.begin_request(%s)", (key,))
        return conn.execute(
            "SELECT cache_id FROM auth.cache_lookup(%s, %s, %s, %s, %s::vector, 0.95)",
            (permissions_version or e["permissions_version"], e["embedding_model"], e["route"], e["evidence"],
             e["qvec"])).fetchall()


def test_cache_lookup_is_scoped_to_the_principal(db, client, super_conn, app_conn):
    """Even with the exact key material of another principal's entry (evidence hash, route,
    embedding), rag_app gets nothing unless the request principal is that entry's tenant AND role."""
    d = _private_docs(db)[0]
    owner = _owner(db, d)
    q = f"cache-scope-probe: {d.bait}"
    assert _ask(client, db.keys[owner], q).status_code == 200
    e = _entry(super_conn, q)
    assert (e["tenant_id"], e["role"]) == (owner.tenant_id, owner.role)
    assert _lookup(app_conn, db.keys[owner], e), "owner should find its own entry"
    assert not _lookup(app_conn, db.keys[owner], e, permissions_version=e["permissions_version"] + 1)
    for who, key in db.keys.items():
        if who != owner:
            assert not _lookup(app_conn, key, e), f"{who} read {owner}'s cache entry"


def test_rag_app_has_no_direct_access_to_cache_or_metrics(db, app_conn):
    key = db.keys[Who("tenant_alpha", "admin")]
    for stmt in ["SELECT count(*) FROM answer_cache", "SELECT count(*) FROM request_metrics",
                 "DELETE FROM answer_cache", "UPDATE answer_cache SET hits = 0",
                 "INSERT INTO request_metrics (request_id, tenant_id, role, endpoint, outcome, latency_ms) "
                 "VALUES (gen_random_uuid(), 'tenant_alpha', 'admin', 'answer', 'ok', 1)"]:
        with pytest.raises(psycopg.errors.InsufficientPrivilege), app_conn.transaction():
            app_conn.execute("SELECT * FROM auth.begin_request(%s)", (key,))
            app_conn.execute(stmt)


def test_cache_functions_need_a_request_principal(db, app_conn):
    qvec = get_embedder(db.settings.embedder).embed_query("anything")
    with pytest.raises(psycopg.errors.InvalidAuthorizationSpecification), app_conn.transaction():
        app_conn.execute("SELECT * FROM auth.cache_lookup(1, 'hash-v1', 'r', %s, %s, 0.95)", ("0" * 64, qvec))
    with pytest.raises(psycopg.errors.InvalidAuthorizationSpecification), app_conn.transaction():
        app_conn.execute("SELECT auth.cache_store(1, 'hash-v1', 'r', %s, 'q', %s, '{}'::jsonb, 60)",
                         ("0" * 64, qvec))


def test_cache_rejects_a_loose_similarity_threshold(db, app_conn):
    """A compromised app cannot turn the semantic cache into 'any question with this evidence'."""
    qvec = get_embedder(db.settings.embedder).embed_query("anything")
    with pytest.raises(psycopg.errors.RaiseException), app_conn.transaction():
        app_conn.execute("SELECT * FROM auth.begin_request(%s)", (db.keys[Who("tenant_alpha", "admin")],))
        app_conn.execute("SELECT * FROM auth.cache_lookup(1, 'hash-v1', 'r', %s, %s, 0.1)", ("0" * 64, qvec))


def test_ops_role_reads_metrics_and_nothing_else(db, client):
    assert _ask(client, db.keys[Who("tenant_alpha", "employee")], "ops-probe: probation period").status_code == 200
    with psycopg.connect(db.settings.dsn("ops")) as conn:
        assert conn.execute("SELECT count(*) FROM request_metrics").fetchone()[0] > 0
        for table in ["chunks", "documents", "answer_cache", "audit_log", "users", "auth.request_context"]:
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(f"SELECT 1 FROM {table} LIMIT 1")
