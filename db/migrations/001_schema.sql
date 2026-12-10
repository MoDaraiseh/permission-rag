-- 001_schema.sql
-- Applied by app/db/bootstrap.py as the superuser, after roles exist.
--
-- Roles (created by bootstrap):
--   rag_owner   NOLOGIN. Owns every table and SECURITY DEFINER function.
--   rag_app     LOGIN, NOBYPASSRLS, owns nothing. The ONLY role the API uses.
--   rag_ingest  LOGIN, BYPASSRLS. Ingestion/seeding only; never used by the API.
--
-- Identity flow for rag_app (see README "Threat model"):
--   1. auth.begin_request(api_key) validates the key, writes a short-lived row
--      in auth.request_context and sets the transaction-local GUC
--      app.request_token to a random token.
--   2. RLS policies resolve the principal through auth.principal_tenant() /
--      auth.principal_role(), which look the token up in auth.request_context.
--      rag_app cannot read or write that table, so it cannot mint a principal
--      by setting GUCs: it would need another live request's random token.
--   3. No token / unknown token / expired token => principal is NULL => 0 rows.
--   The token is returned to the API process (never to the HTTP client) so it
--   can re-enter the same principal in a later transaction of the SAME request
--   (e.g. to audit a failed search after a rollback). It expires in 5 minutes.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA IF NOT EXISTS auth AUTHORIZATION rag_owner;
GRANT USAGE, CREATE ON SCHEMA public TO rag_owner;

SET ROLE rag_owner;

-- ---------------------------------------------------------------- reference
CREATE TABLE public.app_roles (
    role text PRIMARY KEY CHECK (role ~ '^[a-z_]{2,32}$')
);

CREATE TABLE public.tenants (
    tenant_id    text PRIMARY KEY CHECK (tenant_id ~ '^[a-z][a-z0-9_]{1,62}$'),
    display_name text NOT NULL,
    synthetic    boolean NOT NULL DEFAULT true
);

CREATE TABLE public.users (
    user_id        text PRIMARY KEY,
    tenant_id      text NOT NULL REFERENCES public.tenants CHECK (tenant_id <> 'public'),
    role           text NOT NULL REFERENCES public.app_roles,
    api_key_sha256 text NOT NULL UNIQUE CHECK (api_key_sha256 ~ '^[0-9a-f]{64}$'),
    display_name   text,
    active         boolean NOT NULL DEFAULT true
);

-- ---------------------------------------------------------------- content
CREATE TABLE public.documents (
    doc_id              text PRIMARY KEY,
    tenant_id           text NOT NULL REFERENCES public.tenants,
    doc_type            text NOT NULL,
    allowed_roles       text[] NOT NULL CHECK (cardinality(allowed_roles) > 0),
    source              text NOT NULL,
    title               text NOT NULL,
    synthetic           boolean NOT NULL,
    lang                text NOT NULL DEFAULT 'en',
    permissions_version integer NOT NULL,
    metadata            jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (doc_id, tenant_id)
);

CREATE TABLE public.chunks (
    chunk_id            text PRIMARY KEY,
    doc_id              text NOT NULL,
    tenant_id           text NOT NULL,
    allowed_roles       text[] NOT NULL CHECK (cardinality(allowed_roles) > 0),
    source              text NOT NULL,
    doc_type            text NOT NULL,
    synthetic           boolean NOT NULL,
    chunk_index         integer NOT NULL,
    article_no          text,           -- laws: "12", "75", ...
    section_ref         text,           -- contracts/internal docs: "4.2", heading text
    lang                text NOT NULL DEFAULT 'en',
    content             text NOT NULL,
    embedding           vector(1024) NOT NULL,
    embedding_model     text NOT NULL,
    permissions_version integer NOT NULL,
    metadata            jsonb NOT NULL DEFAULT '{}'::jsonb,
    -- A chunk's tenant can never differ from its document's tenant.
    FOREIGN KEY (doc_id, tenant_id) REFERENCES public.documents (doc_id, tenant_id)
        ON DELETE CASCADE ON UPDATE CASCADE
);

CREATE INDEX chunks_embedding_hnsw ON public.chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_tenant_idx ON public.chunks (tenant_id);
CREATE INDEX chunks_allowed_roles_idx ON public.chunks USING gin (allowed_roles);
CREATE INDEX chunks_doc_idx ON public.chunks (doc_id);

-- allowed_roles must only name known roles.
CREATE FUNCTION public.check_allowed_roles(roles text[]) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT NOT EXISTS (
        SELECT 1 FROM unnest(roles) r
        WHERE r NOT IN (SELECT role FROM public.app_roles)
    )
$$;

-- Chunk permission attributes are denormalised for fast filtering, so they
-- must match their parent document exactly. Reject any mismatch.
CREATE FUNCTION public.chunks_match_document() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE d public.documents%ROWTYPE;
BEGIN
    SELECT * INTO d FROM public.documents WHERE doc_id = NEW.doc_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'chunk % references unknown document %', NEW.chunk_id, NEW.doc_id;
    END IF;
    IF NEW.tenant_id IS DISTINCT FROM d.tenant_id
       OR NEW.doc_type IS DISTINCT FROM d.doc_type
       OR NEW.synthetic IS DISTINCT FROM d.synthetic
       OR NEW.permissions_version IS DISTINCT FROM d.permissions_version
       OR NOT (NEW.allowed_roles @> d.allowed_roles AND NEW.allowed_roles <@ d.allowed_roles)
    THEN
        RAISE EXCEPTION 'chunk % permission attributes differ from document %', NEW.chunk_id, NEW.doc_id;
    END IF;
    IF NOT public.check_allowed_roles(NEW.allowed_roles) THEN
        RAISE EXCEPTION 'chunk % has unknown roles %', NEW.chunk_id, NEW.allowed_roles;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER chunks_match_document
    BEFORE INSERT OR UPDATE ON public.chunks
    FOR EACH ROW EXECUTE FUNCTION public.chunks_match_document();

-- Re-applying permissions on a document propagates to its chunks atomically.
CREATE FUNCTION public.documents_propagate_permissions() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NOT public.check_allowed_roles(NEW.allowed_roles) THEN
        RAISE EXCEPTION 'document % has unknown roles %', NEW.doc_id, NEW.allowed_roles;
    END IF;
    IF TG_OP = 'UPDATE' AND (NEW.allowed_roles IS DISTINCT FROM OLD.allowed_roles
        OR NEW.permissions_version IS DISTINCT FROM OLD.permissions_version) THEN
        UPDATE public.chunks
           SET allowed_roles = NEW.allowed_roles,
               permissions_version = NEW.permissions_version
         WHERE doc_id = NEW.doc_id;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER documents_propagate_permissions
    AFTER INSERT OR UPDATE ON public.documents
    FOR EACH ROW EXECUTE FUNCTION public.documents_propagate_permissions();

-- ---------------------------------------------------------------- identity
CREATE TABLE auth.request_context (
    token      uuid PRIMARY KEY,
    request_id uuid NOT NULL UNIQUE,
    user_id    text NOT NULL REFERENCES public.users,
    tenant_id  text NOT NULL,
    role       text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);

CREATE FUNCTION auth.begin_request(p_api_key text)
RETURNS TABLE (token uuid, request_id uuid, user_id text, tenant_id text, role text)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    u   public.users%ROWTYPE;
    tok uuid := gen_random_uuid();
    rid uuid := gen_random_uuid();
BEGIN
    SELECT * INTO u FROM public.users
     WHERE api_key_sha256 = encode(sha256(convert_to(coalesce(p_api_key, ''), 'UTF8')), 'hex')
       AND active;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'invalid credentials' USING ERRCODE = '28000';
    END IF;
    DELETE FROM auth.request_context WHERE expires_at < now() - interval '1 hour';
    INSERT INTO auth.request_context (token, request_id, user_id, tenant_id, role, expires_at)
    VALUES (tok, rid, u.user_id, u.tenant_id, u.role, now() + interval '5 minutes');
    -- is_local = true: the token disappears at COMMIT/ROLLBACK, so a pooled
    -- connection never carries one request's identity into the next.
    PERFORM set_config('app.request_token', tok::text, true);
    RETURN QUERY SELECT tok, rid, u.user_id, u.tenant_id, u.role;
END $$;

-- Current principal, or NULL. Malformed tokens yield NULL (fail closed).
CREATE FUNCTION auth.current_context() RETURNS auth.request_context
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    raw text := nullif(current_setting('app.request_token', true), '');
    tok uuid;
    rc  auth.request_context%ROWTYPE;
BEGIN
    IF raw IS NULL THEN RETURN NULL; END IF;
    BEGIN
        tok := raw::uuid;
    EXCEPTION WHEN invalid_text_representation THEN
        RETURN NULL;
    END;
    -- Tenant and role are read live from users, so deactivating or demoting
    -- a user takes effect on that user's very next query.
    SELECT c.token, c.request_id, c.user_id, u.tenant_id, u.role, c.created_at, c.expires_at
      INTO rc
      FROM auth.request_context c
      JOIN public.users u ON u.user_id = c.user_id AND u.active
     WHERE c.token = tok AND c.expires_at > now();
    IF NOT FOUND THEN RETURN NULL; END IF;
    RETURN rc;
END $$;

CREATE FUNCTION auth.principal_tenant() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT (auth.current_context()).tenant_id
$$;

CREATE FUNCTION auth.principal_role() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT (auth.current_context()).role
$$;

-- ---------------------------------------------------------------- RLS
-- FORCE so that even the owner is subject to policies. Only rag_app gets a
-- policy; every other non-BYPASSRLS role therefore sees zero rows.
-- `(SELECT fn())` makes Postgres evaluate the principal once per query
-- (InitPlan) instead of once per row.
ALTER TABLE public.chunks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chunks FORCE ROW LEVEL SECURITY;
CREATE POLICY chunks_tenant_role_read ON public.chunks
    FOR SELECT TO rag_app
    USING (
        (tenant_id = 'public' OR tenant_id = (SELECT auth.principal_tenant()))
        AND (SELECT auth.principal_role()) = ANY (allowed_roles)
    );

ALTER TABLE public.documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.documents FORCE ROW LEVEL SECURITY;
CREATE POLICY documents_tenant_role_read ON public.documents
    FOR SELECT TO rag_app
    USING (
        (tenant_id = 'public' OR tenant_id = (SELECT auth.principal_tenant()))
        AND (SELECT auth.principal_role()) = ANY (allowed_roles)
    );

-- ---------------------------------------------------------------- audit
CREATE TABLE public.audit_log (
    audit_id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts                  timestamptz NOT NULL DEFAULT clock_timestamp(),
    request_id          uuid NOT NULL,
    user_id             text NOT NULL,
    tenant_id           text NOT NULL,
    role                text NOT NULL,
    query               text NOT NULL,
    retrieved_chunk_ids text[] NOT NULL DEFAULT '{}',
    outcome             text NOT NULL CHECK (outcome IN ('ok', 'error', 'integrity_violation')),
    detail              jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX audit_log_ts_idx ON public.audit_log (ts);
CREATE INDEX audit_log_tenant_idx ON public.audit_log (tenant_id, ts);

-- Append-only, for every role including the owner.
CREATE FUNCTION public.audit_log_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END $$;
CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON public.audit_log
    FOR EACH ROW EXECUTE FUNCTION public.audit_log_immutable();
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON public.audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION public.audit_log_immutable();

-- The principal recorded in the audit log comes from the DB-side request
-- context, not from the caller, so the app cannot misattribute a query. The
-- context is addressed by the secret token (never sent to HTTP clients), not
-- by request_id (which is), so knowing a request_id is not enough to write
-- audit rows in someone else's name.
CREATE FUNCTION auth.write_audit(
    p_token uuid, p_query text, p_chunk_ids text[], p_outcome text, p_detail jsonb
) RETURNS bigint
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE rc auth.request_context%ROWTYPE; new_id bigint;
BEGIN
    SELECT * INTO rc FROM auth.request_context WHERE token = p_token;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown request token';
    END IF;
    INSERT INTO public.audit_log (request_id, user_id, tenant_id, role, query,
                                  retrieved_chunk_ids, outcome, detail)
    VALUES (rc.request_id, rc.user_id, rc.tenant_id, rc.role, p_query,
            coalesce(p_chunk_ids, '{}'), p_outcome, coalesce(p_detail, '{}'::jsonb))
    RETURNING audit_id INTO new_id;
    RETURN new_id;
END $$;

RESET ROLE;

-- ---------------------------------------------------------------- grants
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA auth FROM PUBLIC;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA auth FROM PUBLIC;

-- rag_app: read content (RLS-filtered), call the auth functions. Nothing else.
GRANT USAGE ON SCHEMA auth TO rag_app;
GRANT SELECT ON public.chunks, public.documents TO rag_app;
GRANT EXECUTE ON FUNCTION auth.begin_request(text), auth.current_context(),
    auth.principal_tenant(), auth.principal_role(),
    auth.write_audit(uuid, text, text[], text, jsonb) TO rag_app;

-- rag_ingest: manage content and users. No access to audit or request context.
GRANT SELECT, INSERT, UPDATE, DELETE
    ON public.app_roles, public.tenants, public.users, public.documents, public.chunks
    TO rag_ingest;
