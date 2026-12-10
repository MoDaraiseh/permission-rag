"""Audit logging and the post-query integrity check."""
from __future__ import annotations

import psycopg
import pytest

from app.permissions import Principal
from app.retrieval import retriever as retriever_mod
from app.retrieval.retriever import IntegrityViolation, RetrievedChunk, verify
from tests.leakage.oracle import Who

pytestmark = [pytest.mark.db]


def _chunk(tenant: str, roles: list[str], doc_type: str = "contract") -> RetrievedChunk:
    return RetrievedChunk(f"{tenant}:{doc_type}:x#0000", f"{tenant}:{doc_type}:x", tenant, roles, "s", doc_type,
                          False, None, None, "text", 0.9)


def test_verify_rejects_cross_tenant_and_wrong_role():
    p = Principal("u", "tenant_alpha", "employee")
    verify(p, [_chunk("public", ["employee"], "law"), _chunk("tenant_alpha", ["employee"], "hr_policy")])
    with pytest.raises(IntegrityViolation):
        verify(p, [_chunk("tenant_beta", ["employee"], "hr_policy")])
    with pytest.raises(IntegrityViolation):
        verify(p, [_chunk("tenant_alpha", ["admin", "legal"], "board_minutes")])
    with pytest.raises(IntegrityViolation):
        verify(p, [_chunk("tenant_alpha", ["employee"], "hr_policy")], doc_types=["law"])


def test_retrieval_is_audited_with_db_resolved_principal(db, client, super_conn):
    who = Who("tenant_beta", "hr")
    q = "audit-probe: overtime rules"
    r = client.post("/v1/retrieve", json={"query": q, "top_k": 5},
                    headers={"Authorization": f"Bearer {db.keys[who]}", "X-Tenant-Id": "tenant_alpha"})
    assert r.status_code == 200
    body = r.json()
    row = super_conn.execute(
        "SELECT user_id, tenant_id, role, query, retrieved_chunk_ids, outcome, ts FROM audit_log "
        "WHERE request_id = %s", (body["request_id"],)).fetchone()
    assert row is not None
    user_id, tenant_id, role, query, ids, outcome, ts = row
    assert (tenant_id, role, query, outcome) == ("tenant_beta", "hr", q, "ok")
    assert user_id.endswith("tenant_beta.hr")
    assert ids == [c["chunk_id"] for c in body["chunks"]]
    assert ts is not None


def test_integrity_violation_returns_500_no_content_and_is_audited(db, client, super_conn, monkeypatch):
    """Simulate both DB-side layers failing: the post-check must stop the response."""
    real_search = retriever_mod.search

    def leaky_search(conn, principal, qvec, model, k, doc_types=None):
        rows = real_search(conn, principal, qvec, model, k, doc_types)
        return [*rows, _chunk("tenant_gamma", ["admin"], "board_minutes")]

    monkeypatch.setattr(retriever_mod, "search", leaky_search)
    q = "integrity-probe"
    r = client.post("/v1/retrieve", json={"query": q},
                    headers={"Authorization": f"Bearer {db.keys[Who('tenant_alpha', 'legal')]}"})
    assert r.status_code == 500
    assert "chunks" not in r.json()
    row = super_conn.execute("SELECT outcome, retrieved_chunk_ids, tenant_id FROM audit_log WHERE query = %s "
                             "ORDER BY audit_id DESC LIMIT 1", (q,)).fetchone()
    assert row[0] == "integrity_violation" and row[1] == [] and row[2] == "tenant_alpha"


def test_audit_log_is_append_only(super_conn):
    for stmt in ("UPDATE audit_log SET query = 'x'", "DELETE FROM audit_log", "TRUNCATE audit_log"):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            super_conn.execute(stmt)


def test_app_cannot_misattribute_audit_rows(db):
    """write_audit takes the principal from the DB request context, addressed by the
    secret token. A request_id (which clients see) is not enough to write a row."""
    with psycopg.connect(db.settings.dsn("app")) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("SELECT auth.write_audit(gen_random_uuid(), 'q', '{}', 'ok', '{}'::jsonb)")
        conn.rollback()
        _token, request_id, *_ = conn.execute("SELECT * FROM auth.begin_request(%s)",
                                              (db.keys[Who("tenant_beta", "admin")],)).fetchone()
        conn.commit()
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("SELECT auth.write_audit(%s, 'forged', '{}', 'ok', '{}'::jsonb)", (request_id,))
        conn.rollback()


def test_invalid_key_costs_no_embedding(client, monkeypatch):
    calls = []
    retriever = client.app.state.retriever
    monkeypatch.setattr(retriever.embedder, "embed_query", calls.append)
    r = client.post("/v1/retrieve", json={"query": "x"}, headers={"Authorization": "Bearer rk_nope"})
    assert r.status_code == 401 and calls == []


def test_missing_or_bad_key_is_401(client):
    assert client.post("/v1/retrieve", json={"query": "x"}).status_code == 401
    assert client.post("/v1/retrieve", json={"query": "x"},
                       headers={"Authorization": "Bearer rk_nope"}).status_code == 401


@pytest.mark.parametrize("extra", [{"tenant_id": "tenant_beta"}, {"role": "admin"}, {"user_id": "x"}])
def test_identity_fields_in_body_are_rejected(db, client, extra):
    r = client.post("/v1/retrieve", json={"query": "x", **extra},
                    headers={"Authorization": f"Bearer {db.keys[Who('tenant_alpha', 'employee')]}"})
    assert r.status_code == 422


def test_answer_is_audited_with_cited_chunks(db, client, super_conn):
    who = Who("tenant_alpha", "employee")
    q = "audit-probe: what is the probation period for new hires?"
    r = client.post("/v1/answer", json={"question": q}, headers={"Authorization": f"Bearer {db.keys[who]}"})
    assert r.status_code == 200
    body = r.json()
    rows = super_conn.execute(
        "SELECT tenant_id, role, query, retrieved_chunk_ids, outcome, detail FROM audit_log "
        "WHERE request_id = %s ORDER BY audit_id", (body["request_id"],)).fetchall()
    assert [row[5]["stage"] for row in rows] == ["retrieve", "answer"]
    for tenant_id, role, query, ids, outcome, _ in rows:
        assert (tenant_id, role, query, outcome) == ("tenant_alpha", "employee", q, "ok")
        assert ids == body["retrieved_chunk_ids"]
    detail = rows[1][5]
    assert detail["answerable"] == body["answerable"] and detail["generator"] == body["generator"]
    assert detail["cited_chunk_ids"] == [c["chunk_id"] for c in body["citations"]]


def test_forged_citation_returns_500_and_is_audited(db, client, super_conn, monkeypatch):
    """A generator that cites text which is not in the retrieved chunk must not get through."""
    from app.answer.generators import Citation, Draft, Segment

    service = client.app.state.answers

    class Forger:
        name = "forger"

        def answer(self, question, chunks, model=None):
            assert chunks, "expected retrieved chunks"
            return Draft(True, [Segment("Tenant beta pays SAR 9m.", [Citation(0, 0, 1, "SAR 9,000,000")])], self.name)

    monkeypatch.setattr(service, "answerer", Forger())
    q = "answer-integrity-probe: probation period"
    r = client.post("/v1/answer", json={"question": q},
                    headers={"Authorization": f"Bearer {db.keys[Who('tenant_alpha', 'employee')]}"})
    assert r.status_code == 500 and "SAR" not in r.text
    row = super_conn.execute(
        "SELECT outcome, detail FROM audit_log WHERE query = %s AND detail->>'stage' = 'answer' "
        "ORDER BY audit_id DESC LIMIT 1", (q,)).fetchone()
    assert row is not None and row[0] == "integrity_violation" and row[1]["generator"] == "forger"
