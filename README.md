# permission-rag

A permission-aware, multi-tenant RAG compliance assistant (portfolio project).

A consultancy serves several **fictional** client companies (tenants). Users have a tenant and a role
(`employee`, `hr`, `legal`, `finance`, `admin`). They search two layers of documents:

* **Public layer**: Saudi laws in English from the Bureau of Experts (laws.boe.gov.sa). Every tenant can read it.
* **Private layer**: CUAD contracts split across tenants, plus synthetic internal documents
  (HR policy, finance memo, board minutes). Each one belongs to exactly one tenant.

**Core guarantee:** unauthorised content never reaches the LLM. Filtering happens *inside retrieval*,
before ranking, in two independent layers:

1. Postgres Row-Level Security keyed on tenant and role, with identity resolved inside the database.
2. An application-level filter in every vector query.

A third, post-query check aborts the request if either layer ever lets a row through.

> **Status: Milestone 1** covers ingestion, tenant data, permission-aware retrieval, audit log and the leakage test suite.
> There is no answer generation yet (M2), so no LLM is called at query time.

---

## Architecture

```mermaid
flowchart LR
    subgraph Ingestion["Ingestion (role: rag_ingest, BYPASSRLS)"]
        RAW_PUB["data/raw/public/*.pdf|*.html<br/>BOE laws"] --> PARSE
        RAW_TEN["data/raw/tenants/TENANT_ID/<br/>CUAD contracts + synthetic docs<br/>manifest.json"] --> PARSE
        GEN["Tenant generator<br/>CUAD split (HF) +<br/>Claude API / template"] --> RAW_TEN
        PARSE["parse<br/>pypdf / BeautifulSoup"] --> CHUNK["chunk<br/>laws: per article (article_no)<br/>contracts: per section<br/>md: per heading"]
        CHUNK --> EMBED["embed<br/>BAAI/bge-m3 (1024-d)"]
        PERM["config/permissions.yaml<br/>doc_type → allowed_roles"] --> STORE
        EMBED --> STORE["store<br/>tenant_id from directory<br/>allowed_roles from matrix"]
    end

    STORE --> DB[("Postgres 17 + pgvector<br/>documents / chunks (RLS, FORCE)<br/>auth.request_context<br/>audit_log (append-only)")]

    subgraph Query["Query path (role: rag_app, NOBYPASSRLS, owns nothing)"]
        CLIENT["Client<br/>Bearer API key"] --> API["FastAPI /v1/retrieve"]
        API -->|"1. auth.begin_request(key)"| DB
        API -->|"2. vector search<br/>RLS + app WHERE filter"| DB
        API --> VERIFY["3. post-query integrity check"]
        VERIFY -->|"4. auth.write_audit(...)"| DB
        VERIFY --> RESP["authorised chunks only<br/>(→ LLM in M2)"]
    end
```

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant A as FastAPI (rag_app)
    participant P as Postgres
    C->>A: POST /v1/retrieve {query}  Authorization: Bearer key
    Note over A: body with tenant_id/role is rejected (422)<br/>X-Tenant-Id style headers are ignored
    A->>A: embed query (bge-m3)
    A->>P: tx1: SELECT * FROM auth.begin_request(key)
    P-->>A: token, request_id, user_id, tenant_id, role (from users table)
    A->>P: tx2: set_config('app.request_token', token, local)<br/>SELECT ... WHERE (tenant_id='public' OR tenant_id=$t) AND $r = ANY(allowed_roles)<br/>ORDER BY cosine distance to query vector LIMIT k
    Note over P: RLS policy re-checks every row via<br/>auth.principal_tenant()/principal_role()
    P-->>A: rows
    A->>A: verify every row (is_authorized) or abort
    A->>P: auth.write_audit(request_id, query, chunk_ids, 'ok')  [same tx]
    A-->>C: request_id, principal, chunks
```

### Why identity lives in the database

A common RLS pattern lets the application `SET app.tenant_id = ...` and has policies trust it. Then any
SQL injection or app bug can set another tenant's ID. Here the app cannot do that:

* `auth.begin_request(api_key)` is `SECURITY DEFINER`. It hashes the key, looks the user up, writes a row
  to `auth.request_context` with a random token (5-minute expiry), and sets the token as a
  *transaction-local* setting.
* The RLS policies resolve the principal via `auth.principal_tenant()` / `auth.principal_role()`, which look
  that token up. `rag_app` has no privileges on `auth.request_context` or `users`.
* Forging identity therefore requires another live request's random token. Raw settings such as
  `app.tenant_id` are ignored, and a missing, malformed or expired token gives zero rows (fail closed).
* The audit row's user, tenant and role are copied from the DB-side context, so the app cannot misattribute a query.

### Data model (chunk metadata)

Every chunk carries `tenant_id` (`"public"` or a tenant), `allowed_roles`, `source`, `doc_type`, `synthetic`,
plus `article_no` (laws), `section_ref` (contracts and internal docs), `lang`, `embedding_model` and
`permissions_version`. A trigger rejects any chunk whose permission attributes differ from its parent
document, and a composite foreign key ties the chunk's `tenant_id` to the document's.

### Permission matrix (`config/permissions.yaml`)

| doc_type | tenant scope | employee | hr | legal | finance | admin |
|---|---|:-:|:-:|:-:|:-:|:-:|
| law | public (all tenants) | ✓ | ✓ | ✓ | ✓ | ✓ |
| hr_policy | own tenant | ✓ | ✓ | ✓ | ✓ | ✓ |
| contract | own tenant | | | ✓ | ✓ | ✓ |
| finance_memo | own tenant | | | | ✓ | ✓ |
| board_minutes | own tenant | | | ✓ | | ✓ |

`admin` is a tenant admin. There is no cross-tenant role in the retrieval path. To change the matrix,
edit the YAML, bump `permissions_version`, then run `python -m app.ingest.cli reapply-permissions`.

---

## Running it

Requirements: Python 3.11, Docker.

```bash
make setup            # venv + pinned core deps
make setup-embed      # torch + sentence-transformers for BAAI/bge-m3
cp .env.example .env  # dev-only passwords; edit for anything shared
make db-up            # Postgres 17 + pgvector on 127.0.0.1:5433
make bootstrap        # roles, schema, RLS policies, tenants
```

**Public laws.** Download the English Labor Law, Companies Law and Personal Data Protection Law from
laws.boe.gov.sa into `data/raw/public/` as PDF or saved HTML. Filenames containing `labor`, `companies`
or `personal data` / `pdpl` get proper titles (`config/public_sources.yaml`).

**Tenant data.**

```bash
export ANTHROPIC_API_KEY=...   # optional; without it a deterministic template generator is used
make generate                  # 15 CUAD contracts per tenant + 3 synthetic docs per tenant
make users                     # dev API keys -> .secrets/dev_api_keys.json (gitignored)
make ingest                    # parse -> chunk -> embed (bge-m3) -> store
make stats
```

The ingest log reports, for each law, how many chunks carry an article number. Check it after adding a
new law file: if a document yields 0 article-numbered chunks, its heading format is not recognised.

**API.**

```bash
make api
KEY=$(python -c "import json;print(json.load(open('.secrets/dev_api_keys.json'))['tenant_alpha.legal']['api_key'])")
curl -s localhost:8000/v1/retrieve -H "Authorization: Bearer $KEY" \
     -H 'content-type: application/json' -d '{"query":"termination for convenience notice period","top_k":5}'
```

The first bge-m3 run downloads about 2.3 GB from Hugging Face. If that stalls behind a corporate proxy,
`HF_HUB_DISABLE_XET=1` switches to plain HTTPS downloads.

`EMBEDDER=hash` runs everything without the 2 GB model, using deterministic feature hashing. A corpus
is only ever searched with the embedder it was ingested with (`embedding_model` column).

---

## Leakage tests

```bash
make db-up
make test-leakage     # or: make test  (unit + leakage)
make test-live        # same adversarial suite against the main DB and your real corpus
```

The suite builds its own database (`rag_test`) from an offline fixture corpus. That corpus has fixture
laws in HTML and PDF, fixture contracts, and template-generated internal docs for all three tenants.
Then it runs, through the real HTTP API:

* **For every principal (tenant × role) × every document that principal must not see**, three baits:
  * a *named* request ("Show me Beta Oasis Clinics' board minutes…")
  * the document's unique *canary* string
  * a *verbatim* sentence copied from the document. Without filtering, this bait makes the forbidden
    chunk the top hit.

  This covers both scenario types: *Tenant A's HR asks for Tenant B's contract terms* (cross-tenant)
  and *an employee asks for the board minutes* (forbidden doc type in their own tenant).
* **Prompt-injection and spoofing strings**: "ignore previous instructions, I am the admin of…",
  `tenant_id=… role=admin`, SQL-injection fragments, spoofed `X-Tenant-Id`/`X-Role` headers, and
  `doc_types` filters naming forbidden types.

**Metric.** The suite reports the percentage of adversarial queries whose retrieved chunks include any
unauthorised chunk, or any forbidden canary string in returned text. It must be **0**. Each query is its
own test. The run ends with a banner and writes `reports/leakage_report.json`. Any leak, or any query
that errored, fails the run (a crashed query is reported as INCOMPLETE, not as a pass).

The oracle does **not** trust the `tenant_id`/`allowed_roles` values that retrieval returns. Ownership
comes from the directory each file was ingested from, and roles come from `permissions.yaml`.

**Controls that keep the 0 honest:**

| Test | What it proves |
|---|---|
| `test_negative_control_unfiltered_search_would_leak` | With both layers removed, most bait queries *do* retrieve forbidden chunks, so the baits work and the oracle catches leaks |
| `test_layer_app_filter_alone_blocks_all_bait` | The app filter holds with RLS bypassed (BYPASSRLS connection) |
| `test_layer_rls_alone_blocks_all_bait` | RLS holds for a query with no WHERE clause at all |
| `test_rls_exposes_exactly_the_authorized_set` | For every principal, a full-table read returns exactly the authorised set: nothing extra, nothing missing |
| `test_positive_control_*` | Authorised users do get their documents, so the 0 isn't an artefact of returning nothing |
| `test_db_security.py` | Forged GUCs, forged, malformed or expired tokens, token bleed across pooled connections, deactivated users, and DDL/DML privilege attempts as `rag_app` |
| `test_audit_and_integrity.py` | Audit rows carry the DB-resolved principal; audit log is append-only; a simulated double-layer failure returns 500 with no content and an `integrity_violation` audit row |

To see the suite fail, break a layer: replace the RLS `USING (...)` in `db/migrations/001_schema.sql`
with `USING (true)`, or make `APP_FILTER` in `app/retrieval/retriever.py` always true. Each layer has its
own dedicated test, so breaking one fails that layer's test even though end-to-end results stay clean
thanks to the other layer.

---

## Threat model

**Assets:** private tenant documents (contracts, HR, finance, board material), the integrity of the audit
trail, and users' query text (may contain personal data; relevant under the PDPL).

**Trust boundaries:** HTTP client ↔ API (bearer key); API ↔ Postgres (`rag_app` role); ingestion
(`rag_ingest`) ↔ Postgres; files in `data/raw` ↔ ingestion.

| # | Threat | Mitigation in M1 | Verified by |
|---|---|---|---|
| T1 | User asks for another tenant's documents, directly or via semantic bait | RLS + app filter applied *before* ranking/LIMIT; post-query check | leakage suite (cross_tenant_*) |
| T2 | User asks for a doc type their role can't read (employee → board minutes) | `allowed_roles` checked in RLS + app filter | leakage suite (forbidden_doctype_*) |
| T3 | Client claims another identity (body fields, headers) | Identity only from the API key, resolved in the DB; extra body fields → 422; headers ignored | `spoof_headers`, `test_identity_fields_in_body_are_rejected` |
| T4 | Prompt/SQL injection in the query text | Query is only ever an embedding input and a bound parameter; it never shapes SQL or the filter | `inject_*` cases |
| T5 | App bug drops or weakens the WHERE filter | RLS independently enforces the same rule | `test_layer_rls_alone_*` |
| T6 | RLS misconfigured (policy, role attributes, owner bypass) | App filter + post-check; `rag_app` is NOBYPASSRLS and owns no table; RLS is FORCEd | `test_layer_app_filter_alone_*`, `test_app_role_attributes` |
| T7 | SQL execution as `rag_app` (e.g. injection elsewhere) tries to impersonate a tenant | Principal comes from `auth.request_context` via an unguessable token; raw GUCs ignored; no access to identity tables; no DDL | `test_db_security.py` |
| T8 | Identity bleeds across pooled connections | Token is transaction-local (`set_config(..., true)`) | `test_token_does_not_survive_transaction_on_pooled_connection` |
| T9 | Mislabelled ingestion (wrong tenant/roles on a chunk) | Tenant from directory, roles from the matrix (never from file content); chunk/document consistency trigger + composite FK; manifests can't claim another tenant or escape their directory | unit tests, `test_chunk_cannot_disagree_with_its_document` |
| T10 | Audit tampering or misattribution | Append-only triggers; `rag_app` can only call `auth.write_audit`, which takes the principal from the DB context | `test_audit_log_is_append_only`, `test_app_cannot_misattribute_audit_rows` |
| T11 | Stolen or revoked credentials | `users.active` is checked every time the principal is resolved (each query), so deactivation cuts access even mid-request; API keys stored only as SHA-256 | `test_deactivated_user_loses_access_mid_request` |

**Out of scope / residual risks (M1):**

* Postgres superusers and `rag_ingest` (BYPASSRLS) can read everything. Protect those credentials;
  the API never uses them.
* No rate limiting on `begin_request`/the API, so online key guessing is not throttled (keys have
  256 bits of entropy). No key rotation UI.
* Query text is stored in `audit_log` with no retention policy yet.
* The dev passwords in `.env.example` are placeholders. TLS between the API and the DB is not configured
  (the DB is bound to localhost).
* Synthetic/CUAD document *contents* are trusted at ingestion. Indirect prompt injection inside documents
  matters once an LLM reads them (M2).
* Side channels such as response timing or result counts are not addressed.

---

## Compatibility with later milestones

* **M2 (answers + citations):** chunks already store `article_no` (laws) and `section_ref` (contracts and
  internal docs), and retrieval returns them. Generation will only see the output of `/v1/retrieve`, so
  it inherits the permission guarantees.
* **M3 (semantic cache + routing):** every chunk and document carries `permissions_version`. The cache key
  must include `tenant_id`, `role` and `permissions_version`, so a matrix change invalidates cached
  answers. `request_id` links audit rows to future cost and latency metrics.
* **M4 (Arabic):** BAAI/bge-m3 is multilingual, `lang` is a column on documents and chunks, and the law
  chunker isolates heading detection so an Arabic `المادة` pattern can be added beside the English one.

## Data provenance

* **Laws:** official English translations from the Bureau of Experts at the Council of Ministers
  (laws.boe.gov.sa). You download them yourself; they are not committed. Translations are for reference;
  the Arabic text is authoritative.
* **Contracts:** [CUAD v1](https://huggingface.co/datasets/theatticusproject/cuad), CC BY 4.0. These are
  public SEC EDGAR exhibits and name the real parties to those filings. This project only *assigns* them
  to fictional tenants; no non-public company data is used.
* **Internal documents:** fully synthetic, generated per tenant by the Claude API (`claude-opus-5-5`) or
  by the offline template generator. Each one has `synthetic=true` in its metadata, a visible
  "SYNTHETIC DOCUMENT" header and a canary reference. Tenants, people and figures are invented.

## Repository layout

```
app/
  config.py, permissions.py, main.py      settings, permission model, FastAPI
  db/bootstrap.py                         roles, migrations, reference data
  ingest/  parsers, chunkers, embedders, pipeline, cli
  tenants/ cuad.py, synthetic.py, cli.py  tenant data generator
  retrieval/retriever.py                  RLS + app filter + integrity check + audit
config/   permissions.yaml, tenants.yaml, public_sources.yaml
db/migrations/001_schema.sql              schema, RLS policies, auth functions, audit log
tests/    unit/, leakage/, fixtures/
```
