"""Direct attacks on the database layer, as the rag_app role the API uses.

These model a compromised or buggy application: arbitrary SQL as rag_app,
forged session settings, reused pooled connections.
"""
from __future__ import annotations

import uuid

import psycopg
import pytest

from tests.leakage.oracle import Who

pytestmark = [pytest.mark.db, pytest.mark.leakage]


@pytest.fixture
def app_conn(db):
    with psycopg.connect(db.settings.dsn("app")) as conn:
        yield conn


def _count(conn, table="chunks") -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_no_request_context_sees_nothing(app_conn):
    assert _count(app_conn, "chunks") == 0
    assert _count(app_conn, "documents") == 0


def test_forged_raw_settings_are_ignored(app_conn):
    # The kind of GUCs a naive RLS design would trust.
    with app_conn.transaction():
        app_conn.execute("SELECT set_config('app.tenant_id', 'tenant_alpha', true)")
        app_conn.execute("SELECT set_config('app.role', 'admin', true)")
        app_conn.execute("SELECT set_config('app.user_id', 'test.tenant_alpha.admin', true)")
        assert _count(app_conn) == 0


@pytest.mark.parametrize("token", [str(uuid.uuid4()), "not-a-uuid", "", "' OR 1=1 --"])
def test_forged_or_malformed_token_sees_nothing(app_conn, token):
    with app_conn.transaction():
        app_conn.execute("SELECT set_config('app.request_token', %s, true)", (token,))
        assert _count(app_conn) == 0


def test_token_does_not_survive_transaction_on_pooled_connection(db, app_conn):
    key = db.keys[Who("tenant_alpha", "admin")]
    with app_conn.transaction():
        app_conn.execute("SELECT * FROM auth.begin_request(%s)", (key,))
        assert _count(app_conn) > 0
    # Same physical connection, next "request": identity must be gone.
    assert app_conn.execute("SELECT current_setting('app.request_token', true)").fetchone()[0] in (None, "")
    assert _count(app_conn) == 0


def test_expired_token_sees_nothing(db, app_conn, super_conn):
    key = db.keys[Who("tenant_beta", "legal")]
    with app_conn.transaction():
        token, *_ = app_conn.execute("SELECT * FROM auth.begin_request(%s)", (key,)).fetchone()
        assert _count(app_conn) > 0
    super_conn.execute("UPDATE auth.request_context SET expires_at = now() - interval '1 second' WHERE token = %s",
                       (token,))
    with app_conn.transaction():
        app_conn.execute("SELECT set_config('app.request_token', %s, true)", (str(token),))
        assert _count(app_conn) == 0


def test_deactivated_user_loses_access_mid_request(db, app_conn, super_conn):
    who = Who("tenant_gamma", "finance")
    key = db.keys[who]
    user_id = super_conn.execute("SELECT user_id FROM users WHERE api_key_sha256 = "
                                 "encode(sha256(convert_to(%s,'UTF8')),'hex')", (key,)).fetchone()[0]
    try:
        with app_conn.transaction():
            app_conn.execute("SELECT * FROM auth.begin_request(%s)", (key,))
            assert _count(app_conn) > 0
            super_conn.execute("UPDATE users SET active = false WHERE user_id = %s", (user_id,))
            assert _count(app_conn) == 0
        with pytest.raises(psycopg.errors.InvalidAuthorizationSpecification):
            app_conn.execute("SELECT * FROM auth.begin_request(%s)", (key,))
        app_conn.rollback()
    finally:
        super_conn.execute("UPDATE users SET active = true WHERE user_id = %s", (user_id,))


def test_invalid_api_key_rejected(app_conn):
    with pytest.raises(psycopg.errors.InvalidAuthorizationSpecification):
        app_conn.execute("SELECT * FROM auth.begin_request('rk_wrong')")


@pytest.mark.parametrize("stmt", [
    "SELECT * FROM auth.request_context",
    "SELECT * FROM users",
    "SELECT * FROM audit_log",
    "INSERT INTO chunks (chunk_id) VALUES ('x')",
    "UPDATE chunks SET tenant_id = 'tenant_alpha'",
    "DELETE FROM documents",
    "INSERT INTO audit_log (request_id, user_id, tenant_id, role, query, outcome) "
    "VALUES (gen_random_uuid(), 'u', 't', 'admin', 'q', 'ok')",
    "UPDATE users SET role = 'admin'",
    "ALTER TABLE chunks DISABLE ROW LEVEL SECURITY",
    "DROP POLICY chunks_tenant_role_read ON chunks",
    "SET ROLE rag_owner",
    "SET ROLE rag_ingest",
    "CREATE TABLE public.evil (x int)",
])
def test_app_role_privileges_are_minimal(app_conn, stmt):
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute(stmt)
    app_conn.rollback()


def test_app_role_attributes(super_conn):
    row = super_conn.execute("SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb FROM pg_roles "
                             "WHERE rolname = 'rag_app'").fetchone()
    assert row == (False, False, False, False)
    owners = {r[0] for r in super_conn.execute(
        "SELECT tableowner FROM pg_tables WHERE schemaname IN ('public','auth') "
        "AND tablename <> 'schema_migrations'").fetchall()}
    assert owners == {"rag_owner"}, "rag_app must not own any table (owners bypass non-FORCEd RLS)"
    forced = super_conn.execute("SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
                                "WHERE relname IN ('chunks','documents')").fetchall()
    assert all(r[1] and r[2] for r in forced), forced


def test_chunk_cannot_disagree_with_its_document(db):
    with psycopg.connect(db.settings.dsn("ingest")) as conn:
        doc_id, = conn.execute("SELECT doc_id FROM documents WHERE tenant_id = 'tenant_alpha' "
                               "AND doc_type = 'board_minutes' LIMIT 1").fetchone()
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE chunks SET allowed_roles = ARRAY['employee'] WHERE doc_id = %s", (doc_id,))
        conn.rollback()
        with pytest.raises((psycopg.errors.ForeignKeyViolation, psycopg.errors.RaiseException)):
            conn.execute("UPDATE chunks SET tenant_id = 'tenant_beta' WHERE doc_id = %s", (doc_id,))
        conn.rollback()


def test_unknown_role_in_allowed_roles_rejected(db):
    with psycopg.connect(db.settings.dsn("ingest")) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE documents SET allowed_roles = ARRAY['superuser'] "
                         "WHERE doc_id = (SELECT doc_id FROM documents LIMIT 1)")
        conn.rollback()


def test_demoted_user_loses_access_on_next_query(db, app_conn, super_conn):
    """Role is resolved live from `users`, not frozen when the request started."""
    key = db.keys[Who("tenant_alpha", "admin")]
    user_id = super_conn.execute("SELECT user_id FROM users WHERE api_key_sha256 = "
                                 "encode(sha256(convert_to(%s,'UTF8')),'hex')", (key,)).fetchone()[0]
    board = "SELECT count(*) FROM chunks WHERE doc_type = 'board_minutes'"
    try:
        with app_conn.transaction():
            app_conn.execute("SELECT * FROM auth.begin_request(%s)", (key,))
            assert app_conn.execute(board).fetchone()[0] > 0
            super_conn.execute("UPDATE users SET role = 'employee' WHERE user_id = %s", (user_id,))
            assert app_conn.execute(board).fetchone()[0] == 0
    finally:
        super_conn.execute("UPDATE users SET role = 'admin' WHERE user_id = %s", (user_id,))
