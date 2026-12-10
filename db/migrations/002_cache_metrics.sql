-- 002_cache_metrics.sql  (Milestone 3)
-- Semantic answer cache + per-request metrics.
--
-- answer_cache
--   rag_app has NO privilege on the table. It reads and writes entries only
--   through auth.cache_lookup / auth.cache_store, which take tenant and role
--   from the live request context (the transaction-local request token, as for
--   the chunk RLS policies), never from arguments. On top of that the table is
--   under FORCE RLS with a policy for rag_owner (the functions' definer) that
--   only exposes rows of the current principal's tenant AND role.
--
--   An entry is reused only when ALL of these match the current request:
--     tenant, role                       (from the request context)
--     permissions_version                (config/permissions.yaml)
--     embedding_model, route             (same retrieval space, same generator/model)
--     evidence_sha256                    (ordered retrieved chunk ids + their
--                                         permissions_version + content hash)
--     question similarity >= threshold   (cosine, on the question embedding)
--   and the entry has not expired. Retrieval still runs on every request, so a
--   permission change, re-ingest or deactivated user changes the evidence (or
--   fails authentication) before the cache is even consulted.
--
-- request_metrics
--   One row per answer request: route, model, tokens, cost, latency, cache hit.
--   No question text and no content. Written through auth.record_metrics (principal
--   from the request token, like auth.write_audit); read by rag_ops for the
--   cost / latency dashboard.

SET ROLE rag_owner;

-- ---------------------------------------------------------------- cache
CREATE TABLE public.answer_cache (
    cache_id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id           text NOT NULL REFERENCES public.tenants CHECK (tenant_id <> 'public'),
    role                text NOT NULL REFERENCES public.app_roles,
    permissions_version integer NOT NULL,
    embedding_model     text NOT NULL,
    route               text NOT NULL,
    evidence_sha256     text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    question            text NOT NULL,
    question_embedding  vector(1024) NOT NULL,
    draft               jsonb NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    expires_at          timestamptz NOT NULL,
    hits                integer NOT NULL DEFAULT 0,
    last_hit_at         timestamptz
);
CREATE INDEX answer_cache_key_idx ON public.answer_cache
    (tenant_id, role, permissions_version, evidence_sha256, route, embedding_model);
CREATE INDEX answer_cache_expiry_idx ON public.answer_cache (expires_at);

ALTER TABLE public.answer_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.answer_cache FORCE ROW LEVEL SECURITY;
CREATE POLICY answer_cache_principal ON public.answer_cache
    FOR ALL TO rag_owner
    USING (tenant_id = (SELECT auth.principal_tenant()) AND role = (SELECT auth.principal_role()))
    WITH CHECK (tenant_id = (SELECT auth.principal_tenant()) AND role = (SELECT auth.principal_role()));

-- Best match for the current principal, or no row. Counts the hit.
CREATE FUNCTION auth.cache_lookup(
    p_permissions_version integer, p_embedding_model text, p_route text,
    p_evidence_sha256 text, p_qvec public.vector, p_min_similarity double precision
) RETURNS TABLE (cache_id bigint, draft jsonb, similarity double precision)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ctx auth.request_context%ROWTYPE := auth.current_context();
    hit_id bigint; hit_draft jsonb; hit_sim double precision;
BEGIN
    IF ctx.token IS NULL THEN
        RAISE EXCEPTION 'no request principal' USING ERRCODE = '28000';
    END IF;
    IF p_min_similarity IS NULL OR p_min_similarity < 0.8 OR p_min_similarity > 1 THEN
        RAISE EXCEPTION 'cache similarity threshold must be in [0.8, 1]';
    END IF;
    SELECT c.cache_id, c.draft, 1 - (c.question_embedding OPERATOR(public.<=>) p_qvec)
      INTO hit_id, hit_draft, hit_sim
      FROM public.answer_cache c
     WHERE c.tenant_id = ctx.tenant_id
       AND c.role = ctx.role
       AND c.permissions_version = p_permissions_version
       AND c.embedding_model = p_embedding_model
       AND c.route = p_route
       AND c.evidence_sha256 = p_evidence_sha256
       AND c.expires_at > now()
     ORDER BY c.question_embedding OPERATOR(public.<=>) p_qvec, c.cache_id DESC
     LIMIT 1;
    IF hit_id IS NULL OR hit_sim < p_min_similarity THEN
        RETURN;
    END IF;
    UPDATE public.answer_cache c SET hits = c.hits + 1, last_hit_at = now() WHERE c.cache_id = hit_id;
    RETURN QUERY SELECT hit_id, hit_draft, hit_sim;
END $$;

-- Store an entry for the current principal. Also drops that principal's expired entries.
CREATE FUNCTION auth.cache_store(
    p_permissions_version integer, p_embedding_model text, p_route text,
    p_evidence_sha256 text, p_question text, p_qvec public.vector, p_draft jsonb, p_ttl_seconds integer
) RETURNS bigint
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ctx auth.request_context%ROWTYPE := auth.current_context();
    new_id bigint;
BEGIN
    IF ctx.token IS NULL THEN
        RAISE EXCEPTION 'no request principal' USING ERRCODE = '28000';
    END IF;
    IF p_ttl_seconds IS NULL OR p_ttl_seconds < 1 OR p_ttl_seconds > 30 * 86400 THEN
        RAISE EXCEPTION 'cache ttl must be between 1 second and 30 days';
    END IF;
    DELETE FROM public.answer_cache c
     WHERE c.tenant_id = ctx.tenant_id AND c.role = ctx.role AND c.expires_at <= now();
    INSERT INTO public.answer_cache (tenant_id, role, permissions_version, embedding_model, route,
                                     evidence_sha256, question, question_embedding, draft, expires_at)
    VALUES (ctx.tenant_id, ctx.role, p_permissions_version, p_embedding_model, p_route,
            p_evidence_sha256, p_question, p_qvec, p_draft,
            now() + make_interval(secs => p_ttl_seconds))
    RETURNING answer_cache.cache_id INTO new_id;
    RETURN new_id;
END $$;

-- ---------------------------------------------------------------- metrics
CREATE TABLE public.request_metrics (
    metric_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ts                 timestamptz NOT NULL DEFAULT clock_timestamp(),
    request_id         uuid NOT NULL,
    tenant_id          text NOT NULL,
    role               text NOT NULL,
    endpoint           text NOT NULL,
    outcome            text NOT NULL CHECK (outcome IN ('ok', 'error', 'integrity_violation')),
    generator          text,
    route_rule         text,
    model              text,
    cache_hit          boolean NOT NULL DEFAULT false,
    answerable         boolean,
    input_tokens       integer NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens      integer NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cache_read_tokens  integer NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
    cache_write_tokens integer NOT NULL DEFAULT 0 CHECK (cache_write_tokens >= 0),
    cost_usd           numeric(12, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    latency_ms         numeric(10, 1) NOT NULL CHECK (latency_ms >= 0),
    retrieval_ms       numeric(10, 1),
    generation_ms      numeric(10, 1)
);
CREATE INDEX request_metrics_ts_idx ON public.request_metrics (ts);

ALTER TABLE public.request_metrics ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.request_metrics FORCE ROW LEVEL SECURITY;
-- Operator view across tenants: metadata only, no content or question text.
CREATE POLICY request_metrics_ops_read ON public.request_metrics FOR SELECT TO rag_ops USING (true);
CREATE POLICY request_metrics_owner_insert ON public.request_metrics FOR INSERT TO rag_owner WITH CHECK (true);

-- Returns nothing: the definer has an INSERT policy only (RETURNING would need SELECT).
CREATE FUNCTION auth.record_metrics(p_token uuid, p_m jsonb) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE rc auth.request_context%ROWTYPE;
BEGIN
    SELECT * INTO rc FROM auth.request_context WHERE token = p_token;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown request token';
    END IF;
    INSERT INTO public.request_metrics (
        request_id, tenant_id, role, endpoint, outcome, generator, route_rule, model, cache_hit,
        answerable, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd,
        latency_ms, retrieval_ms, generation_ms)
    VALUES (
        rc.request_id, rc.tenant_id, rc.role,
        coalesce(p_m->>'endpoint', 'answer'), coalesce(p_m->>'outcome', 'ok'),
        p_m->>'generator', p_m->>'route_rule', p_m->>'model',
        coalesce((p_m->>'cache_hit')::boolean, false), (p_m->>'answerable')::boolean,
        coalesce((p_m->>'input_tokens')::integer, 0), coalesce((p_m->>'output_tokens')::integer, 0),
        coalesce((p_m->>'cache_read_tokens')::integer, 0), coalesce((p_m->>'cache_write_tokens')::integer, 0),
        coalesce((p_m->>'cost_usd')::numeric, 0), (p_m->>'latency_ms')::numeric,
        (p_m->>'retrieval_ms')::numeric, (p_m->>'generation_ms')::numeric);
END $$;

RESET ROLE;

-- ---------------------------------------------------------------- grants
REVOKE ALL ON public.answer_cache, public.request_metrics FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION auth.cache_lookup(integer, text, text, text, public.vector, double precision),
    auth.cache_store(integer, text, text, text, text, public.vector, jsonb, integer),
    auth.record_metrics(uuid, jsonb) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION auth.cache_lookup(integer, text, text, text, public.vector, double precision),
    auth.cache_store(integer, text, text, text, text, public.vector, jsonb, integer),
    auth.record_metrics(uuid, jsonb) TO rag_app;

-- rag_ops: the dashboard role. Metrics only; no content, cache, audit or users.
GRANT SELECT ON public.request_metrics TO rag_ops;
