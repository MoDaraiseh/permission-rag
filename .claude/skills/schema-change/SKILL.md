---
name: schema-change
description: How to change the Postgres schema of permission-rag (new table, column, function, policy or grant) through a numbered migration without weakening row-level security or the DB-side identity model. Use when editing anything under db/migrations/, adding a table or column, or touching RLS, roles or auth.* functions.
---

# Change the schema

## Never edit an applied migration

`app/db/bootstrap.py` applies every `db/migrations/*.sql` in name order once and records it in
`public.schema_migrations`. Add a new file, `003_<what>.sql`; editing `001` or `002` would not
reach existing databases. Each migration runs in one transaction as the superuser.

## Security checklist for the new SQL

- New tables are owned by `rag_owner` (NOLOGIN). If they hold tenant data: `ENABLE` and `FORCE ROW
  LEVEL SECURITY`, with policies keyed on the principal from `auth.current_context()` (tenant AND
  role), never on a value the caller passes.
- `REVOKE ALL ... FROM PUBLIC`, then grant the minimum: `rag_app` gets no direct table access if a
  function can do the job; `rag_ops` only reads metrics; `rag_ingest` writes ingested data.
- Functions that need the caller's identity are `SECURITY DEFINER` in schema `auth`, with
  `SET search_path = pg_catalog, pg_temp`, schema-qualified names in the body, and they read the
  principal from `auth.current_context()` (which needs the transaction-local request token).
  Revoke EXECUTE from PUBLIC and grant it to the one role that calls it.
- Under FORCE RLS a SECURITY DEFINER function runs as the owner, so the owner needs a policy for
  every command it performs (an `INSERT ... RETURNING` also needs a SELECT policy).
- New chunk/document columns: if they carry permission attributes, the consistency trigger and the
  composite foreign key must cover them.

## Apply and test

1. `make bootstrap` on `ragdb` (idempotent; only new migrations run). The test suite builds
   `rag_test` from scratch, so it always applies every migration.
2. Add tests in `tests/leakage/test_db_security.py` (or `test_cache.py`) that act as `rag_app`:
   direct reads/writes are refused, a forged or missing token gets nothing, another tenant or role
   gets nothing.
3. Run the `verify` skill.

## Docs

README: the architecture diagram if a table or role is new, the threat-model table (threat,
mitigation, verifying test), and the "Full pipeline" note that `make bootstrap` applies the new
migration.
