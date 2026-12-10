"""Create DB roles, apply migrations, seed reference data.

    python -m app.db.bootstrap            # main database
    python -m app.db.bootstrap --db rag_test --recreate

Runs as the Postgres superuser. Idempotent apart from --recreate.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import psycopg
import yaml
from psycopg import sql

from app.config import ROOT, Settings, get_settings
from app.permissions import PUBLIC_TENANT, load_matrix

MIGRATIONS_DIR = ROOT / "db" / "migrations"


def _ensure_role(cur: psycopg.Cursor, name: str, password: str | None, attrs: str) -> None:
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,))
    verb = "ALTER" if cur.fetchone() else "CREATE"
    stmt = sql.SQL(verb + " ROLE {} " + attrs).format(sql.Identifier(name))
    if password is not None:
        stmt = stmt + sql.SQL(" PASSWORD {}").format(sql.Literal(password))
    cur.execute(stmt)


def ensure_roles(s: Settings) -> None:
    with psycopg.connect(s.dsn("super", db="postgres"), autocommit=True) as conn, conn.cursor() as cur:
        _ensure_role(cur, "rag_owner", None, "NOLOGIN NOSUPERUSER NOBYPASSRLS")
        _ensure_role(cur, "rag_app", s.rag_app_password,
                     "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT")
        _ensure_role(cur, "rag_ingest", s.rag_ingest_password,
                     "LOGIN NOSUPERUSER BYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT")
        _ensure_role(cur, "rag_ops", s.rag_ops_password,
                     "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT")


def ensure_database(s: Settings, db: str, recreate: bool) -> None:
    with psycopg.connect(s.dsn("super", db="postgres"), autocommit=True) as conn, conn.cursor() as cur:
        if recreate:
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db)))
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db,))
        if not cur.fetchone():
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))


def apply_migrations(s: Settings, db: str) -> list[str]:
    applied: list[str] = []
    with psycopg.connect(s.dsn("super", db=db), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS public.schema_migrations (version text PRIMARY KEY, "
                    "applied_at timestamptz NOT NULL DEFAULT now())")
        cur.execute("REVOKE ALL ON public.schema_migrations FROM PUBLIC")
        cur.execute("SELECT version FROM public.schema_migrations")
        done = {r[0] for r in cur.fetchall()}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in done:
                continue
            with conn.transaction():
                cur.execute(path.read_text())
                cur.execute("INSERT INTO public.schema_migrations (version) VALUES (%s)", (path.name,))
            applied.append(path.name)
    return applied


def seed_reference_data(s: Settings, db: str) -> None:
    matrix = load_matrix(s.permissions_file)
    tenants = yaml.safe_load(Path(s.tenants_file).read_text())["tenants"]
    with psycopg.connect(s.dsn("ingest", db=db)) as conn, conn.cursor() as cur:
        for role in matrix.roles:
            cur.execute("INSERT INTO app_roles (role) VALUES (%s) ON CONFLICT DO NOTHING", (role,))
        cur.execute(
            "INSERT INTO tenants (tenant_id, display_name, synthetic) VALUES (%s, %s, false) "
            "ON CONFLICT (tenant_id) DO NOTHING",
            (PUBLIC_TENANT, "Public layer (Saudi laws, BOE English translations)"),
        )
        for t in tenants:
            cur.execute(
                "INSERT INTO tenants (tenant_id, display_name, synthetic) VALUES (%s, %s, true) "
                "ON CONFLICT (tenant_id) DO UPDATE SET display_name = EXCLUDED.display_name",
                (t["tenant_id"], t["name"]),
            )


def bootstrap(db: str | None = None, recreate: bool = False, settings: Settings | None = None) -> None:
    s = settings or get_settings()
    db = db or s.postgres_db
    ensure_roles(s)
    ensure_database(s, db, recreate)
    applied = apply_migrations(s, db)
    seed_reference_data(s, db)
    print(f"[bootstrap] db={db} applied={applied or 'none (up to date)'}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=None)
    ap.add_argument("--recreate", action="store_true", help="drop and recreate the database first")
    args = ap.parse_args()
    bootstrap(args.db, args.recreate)


if __name__ == "__main__":
    main()
