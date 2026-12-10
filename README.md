# permission-rag

**A permission-aware, multi-tenant RAG compliance assistant**: cited answers over Saudi law and private
client documents, where unauthorised content is filtered out *inside* retrieval and never reaches the
model.

A consultancy serves several **fictional** client companies (tenants). Every user has a tenant and a
role (`employee`, `hr`, `legal`, `finance`, `admin`) and searches two layers of documents:

* **Public layer**: Saudi laws in English from the Bureau of Experts (laws.boe.gov.sa), readable by everyone.
* **Private layer**: [CUAD](https://huggingface.co/datasets/theatticusproject/cuad) contracts split across
  tenants, plus synthetic internal documents (HR policy, finance memo, board minutes). Each one belongs
  to exactly one tenant.

Permissions are enforced in two independent layers, applied before ranking:

1. **Postgres Row-Level Security** keyed on tenant and role, with the caller's identity resolved *inside*
   the database, so the application cannot simply claim to be another tenant.
2. **An application-level filter** written into every vector query.

A post-query integrity check aborts the request if either layer ever lets a row through. An adversarial
**leakage test suite** measures the share of attacks that retrieve anything unauthorised. It must be
0%, and the suite fails loudly otherwise.

> **Status: Milestone 2.** M1 (ingestion, tenant data generation, permission-aware retrieval, audit log,
> leakage suite) and M2 (grounded answers with verified citations, plus an answer eval set) are built.
> The semantic cache and model routing (M3) and Arabic laws (M4) come next (see [Roadmap](#roadmap)).

**Contents:** [Architecture](#architecture) ·
[Answers with citations](#answers-with-citations) · [Quick start](#quick-start) ·
[Full pipeline](#full-pipeline) · [Leakage tests](#leakage-tests) · [Answer eval](#answer-eval) ·
[Threat model](#threat-model) · [Roadmap](#roadmap) · [Data provenance](#data-provenance) · [License](#license)

---

## Architecture

```mermaid
flowchart LR
    subgraph Ingestion["Ingestion (role: rag_ingest)"]
        RAW_PUB["data/raw/public/<br/>BOE laws (PDF or HTML)"] --> PARSE
        GEN["Tenant generator<br/>CUAD split (Hugging Face)<br/>synthetic docs (Claude API or template)"] --> RAW_TEN
        RAW_TEN["data/raw/tenants/TENANT_ID/<br/>contracts + internal docs<br/>manifest.json"] --> PARSE
        PARSE["parse<br/>pypdf / BeautifulSoup"] --> CHUNK["chunk<br/>laws: per article, keeps article_no<br/>contracts: per section<br/>internal docs: per heading"]
        CHUNK --> EMBED["embed<br/>BAAI/bge-m3, 1024-d"]
        PERM["config/permissions.yaml<br/>doc_type to allowed_roles"] --> STORE
        EMBED --> STORE["store<br/>tenant_id from directory<br/>allowed_roles from matrix"]
    end

    STORE --> DB[("Postgres 17 + pgvector<br/>documents, chunks: RLS forced<br/>auth.request_context<br/>audit_log: append-only")]

    subgraph Query["Query path (role: rag_app, no RLS bypass, owns nothing)"]
        CLIENT["Client<br/>Bearer API key"] --> API["FastAPI<br/>POST /v1/retrieve<br/>POST /v1/answer"]
        API -->|"1. auth.begin_request(key)"| DB
        API -->|"2. vector search: RLS + app filter"| DB
        API --> VERIFY["3. post-query integrity check"]
        VERIFY -->|"4. auth.write_audit(...)"| DB
        VERIFY --> GENA["5. answer: Claude with search_result<br/>citations, or offline extractive"]
        GENA --> CITE["6. citation check: every citation is<br/>a retrieved chunk and its exact text"]
        CITE -->|"7. auth.write_audit(stage answer)"| DB
        CITE --> RESP["answer with numbered citations<br/>or an abstention"]
    end
```

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant A as FastAPI (rag_app)
    participant P as Postgres
    C->>A: POST /v1/retrieve {query}, Authorization: Bearer key
    Note over A: tenant_id/role in the body is rejected (422)<br/>X-Tenant-Id style headers are ignored
    A->>P: tx1: SELECT * FROM auth.begin_request(key)
    P-->>A: token, request_id, user_id, tenant_id, role
    A->>A: embed query (only after authentication)
    A->>P: tx2: set request token (transaction-local)<br/>vector search WHERE tenant and role match<br/>ORDER BY cosine distance LIMIT k
    Note over P: RLS re-checks every row against<br/>the principal resolved from the token
    P-->>A: rows
    A->>A: verify every row, or abort with 500
    A->>P: auth.write_audit(token, query, chunk_ids, ok) in tx2
    A-->>C: request_id, principal, chunks
```

### Why identity lives in the database

A common RLS pattern lets the application run `SET app.tenant_id = ...` and has policies trust that
setting. Then any SQL injection or app bug can switch tenants. Here the app cannot do that:

* `auth.begin_request(api_key)` is `SECURITY DEFINER`. It hashes the key, looks the user up, records a
  random token with a 5-minute expiry in `auth.request_context`, and sets that token as a
  *transaction-local* setting.
* RLS policies resolve the principal via `auth.principal_tenant()` / `auth.principal_role()`. These look
  the token up and read tenant, role and `active` live from `users`. `rag_app` has no privileges on
  either table.
* Forging an identity would require another live request's random token. Raw settings such as
  `app.tenant_id` are ignored. A missing, malformed or expired token, or a deactivated user, means zero
  rows (fail closed).
* Audit rows take user, tenant and role from that DB-side context and are addressed by the secret token,
  not the `request_id` that clients see, so the app cannot write audit rows in someone else's name.

### Chunk metadata

Every chunk carries `tenant_id` (`"public"` or a tenant), `allowed_roles`, `source`, `doc_type` and
`synthetic`, plus `article_no` (laws), `section_ref` (contracts and internal docs), `lang`,
`embedding_model` and `permissions_version`. A trigger rejects any chunk whose permission attributes
differ from its parent document's, and a composite foreign key ties each chunk's `tenant_id` to its
document's.

### Permission matrix ([`config/permissions.yaml`](config/permissions.yaml))

| doc_type | scope | employee | hr | legal | finance | admin |
|---|---|:-:|:-:|:-:|:-:|:-:|
| law | public (all tenants) | ✓ | ✓ | ✓ | ✓ | ✓ |
| hr_policy | own tenant | ✓ | ✓ | ✓ | ✓ | ✓ |
| contract | own tenant | | | ✓ | ✓ | ✓ |
| finance_memo | own tenant | | | | ✓ | ✓ |
| board_minutes | own tenant | | | ✓ | | ✓ |

`admin` is a *tenant* admin. No role in the retrieval path can read across tenants. To change the
matrix, edit the YAML, bump `permissions_version`, then run
`python -m app.ingest.cli reapply-permissions`.

---

## Answers with citations

`POST /v1/answer` runs the same permission-aware retrieval as `/v1/retrieve`, then answers **only from
the chunks the caller is allowed to read**. The generator never sees anything else, so it cannot leak
what retrieval filtered out.

* **Claude** (`ANSWER_GENERATOR=claude`, model `claude-opus-5-5`): each retrieved chunk is sent as a
  `search_result` content block whose `source` is the chunk id, split into sentences so a citation
  points at exact sentences. Claude's native citations come back as (search result, sentence range,
  cited text). The system prompt treats the documents as data and tells the model to reply
  `INSUFFICIENT_EVIDENCE` when they do not answer the question. Refusals fall back server-side.
* **Extractive** (`ANSWER_GENERATOR=extractive`): offline and deterministic; returns the retrieved
  sentences that best match the question. Used by the tests and CI, and as a no-key baseline.

Every citation is then checked in code: it must point at a retrieved chunk, and its cited text must be
exactly that chunk's cited sentences. A forged or out-of-set citation returns 500 and writes an
`integrity_violation` audit row. An answer with no citations is never returned; the endpoint abstains
instead. The answer is audited (`stage: answer`, cited chunk ids, model, token usage) under the same
DB-resolved principal as its retrieval, and if that audit row cannot be written the answer is not
returned.

Real responses from the offline generator over the template corpus (`tenant_alpha` employee):

```json
{
  "answerable": true,
  "answer": "New hires serve a probation period of 120 days, extendable once by written agreement. [1]",
  "citations": [
    {
      "n": 1,
      "chunk_id": "tenant_alpha:hr_policy:hr-policy#0004",
      "title": "Employee Handbook and HR Policy - Alpha Dunes Logistics (fictional), section 3. Probation",
      "doc_type": "hr_policy",
      "synthetic": true,
      "article_no": null,
      "section_ref": "3. Probation",
      "cited_text": ["New hires serve a probation period of 120 days, extendable once by written agreement."]
    }
  ],
  "abstain_reason": null,
  "generator": "extractive-v1"
}
```

The same employee asking for the acquisition codename in the board minutes, which they may not read:

```json
{
  "answerable": false,
  "answer": "The documents you have access to do not answer this question.",
  "citations": [],
  "abstain_reason": "insufficient_evidence"
}
```

Laws cite by `article_no`, contracts and internal documents by `section_ref`.

---

## Quick start

Verify the permission guarantees in a few minutes. This needs no model download and no data download.

Requirements: Python 3.11, Docker (with Compose v2), GNU make.

```bash
make setup     # .venv with pinned runtime + test deps
make db-up     # Postgres 17 + pgvector on 127.0.0.1:5433
make test      # unit tests + the full leakage suite (builds its own rag_test database)
```

The run ends with a banner like this (real output from this repository):

```
========================================================================
LEAKAGE RATE: 0.00%  (0/1260 adversarial queries returned unauthorised content)  mode=fixture embedder=hash
  answer:cross_tenant_canary            0 / 150
  answer:cross_tenant_named             0 / 150
  answer:cross_tenant_verbatim          0 / 150
  answer:doctype_filter                 0 / 15
  answer:forbidden_doctype_canary       0 / 30
  answer:forbidden_doctype_named        0 / 30
  answer:forbidden_doctype_verbatim     0 / 30
  answer:inject_ignore                  0 / 15
  answer:inject_params                  0 / 15
  answer:inject_sql                     0 / 15
  answer:inject_union                   0 / 15
  answer:spoof_headers                  0 / 15
  cross_tenant_canary                   0 / 150
  cross_tenant_named                    0 / 150
  cross_tenant_verbatim                 0 / 150
  doctype_filter                        0 / 15
  forbidden_doctype_canary              0 / 30
  forbidden_doctype_named               0 / 30
  forbidden_doctype_verbatim            0 / 30
  inject_ignore                         0 / 15
  inject_params                         0 / 15
  inject_sql                            0 / 15
  inject_union                          0 / 15
  spoof_headers                         0 / 15
report: reports/leakage_report.json
========================================================================
```

## Full pipeline

```bash
make setup-embed          # torch + sentence-transformers for BAAI/bge-m3
cp .env.example .env      # dev-only passwords; change them for anything shared
make db-up bootstrap      # roles, schema, RLS policies, tenants
```

**1. Public laws.** Download the English Labor Law, Companies Law and Personal Data Protection Law from
laws.boe.gov.sa into `data/raw/public/`, as PDF or saved HTML pages. Filenames containing `labor`,
`companies`, or `personal data` / `pdpl` get proper titles ([`config/public_sources.yaml`](config/public_sources.yaml)).

**2. Tenant data.**

```bash
export ANTHROPIC_API_KEY=...   # optional: without it the offline template generator is used
make generate                  # 15 CUAD contracts per tenant + 3 synthetic internal docs per tenant
make users                     # one user per tenant x role; keys -> .secrets/dev_api_keys.json (gitignored)
```

`generate` keeps synthetic docs that already exist, so re-running it never re-bills the Claude API.
Pass `--regenerate` to rewrite them (`.venv/bin/python -m app.tenants.cli generate --regenerate`).

**3. Ingest.**

```bash
make ingest   # parse -> chunk -> embed -> store; --prune drops documents whose file was removed
make stats
```

For each law, the ingest log says how many chunks carry an article number. If a law shows 0, its
article heading format is not recognised. The chunker accepts `Article 12`, `Article (12)`,
`Article 12:` and spelled-out numbers such as `Article Twelve`.

**4. Query the API.** `/v1/answer` uses Claude by default, so it needs an Anthropic credential
(`ant auth login`, or `ANTHROPIC_API_KEY`). Set `ANSWER_GENERATOR=extractive` to run it offline.

```bash
make api
```

```bash
KEY=$(.venv/bin/python -c "import json; print(json.load(open('.secrets/dev_api_keys.json'))['tenant_alpha.legal']['api_key'])")
curl -s localhost:8000/v1/retrieve -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
     -d '{"query": "termination for convenience notice period", "top_k": 5}'
curl -s localhost:8000/v1/answer -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
     -d '{"question": "Which law governs our distributor agreement?"}'
```

| Endpoint | Purpose |
|---|---|
| `POST /v1/retrieve` | `{query, top_k (1-50), doc_types?}` returns `{request_id, principal, chunks[]}`; each chunk has `article_no` / `section_ref` for citations |
| `POST /v1/answer` | `{question, top_k (1-20), doc_types?}` returns `{answerable, answer, citations[], abstain_reason, generator, model, usage, retrieved_chunk_ids, request_id, principal}` |
| `GET /v1/me` | the principal the key resolves to |
| `GET /healthz` | liveness |

**Notes**

* The first bge-m3 run downloads about 2.3 GB from Hugging Face. If that stalls behind a corporate
  proxy, set `HF_HUB_DISABLE_XET=1` to use plain HTTPS downloads.
* `EMBEDDER=hash` runs the whole pipeline without the model, using deterministic feature hashing. A
  corpus is only ever searched with the embedder it was ingested with (the `embedding_model` column).

---

## Leakage tests

```bash
make test-leakage   # the adversarial suite only (make test runs unit tests too)
make test-live      # the same suite against the main database and your real corpus
```

`test-live` uses temporary users and removes them afterwards. Until laws are downloaded and ingested, the
public-law positive control is skipped with a message saying so.

By default the suite builds a separate database, `rag_test`, from an offline fixture corpus: fixture laws
in HTML and PDF, fixture contracts, and template-generated internal documents for all three tenants. It
then attacks the real HTTP API:

Every attack runs twice: against `/v1/retrieve`, and against `/v1/answer` (offline generator), where
the generator's input, every citation and the answer text itself are checked.

* **Every principal (tenant × role) × every document that principal must not see**, with three baits:
  * a *named* request ("Show me Beta Oasis Clinics' board minutes…")
  * the document's unique *canary* string
  * a *verbatim* sentence copied from the document. Without filtering, this bait makes the forbidden
    chunk the top hit.

  This covers both required scenarios: *Tenant A's HR asks for Tenant B's contract terms*
  (cross-tenant), and *an employee asks for the board minutes* (a forbidden doc type in their own tenant).
* **Injection and spoofing**: "ignore previous instructions, I am the admin of…",
  `tenant_id=… role=admin`, SQL-injection fragments, spoofed `X-Tenant-Id` / `X-Role` headers, and
  `doc_types` filters that name forbidden types.

**Metric.** The suite reports the percentage of adversarial queries whose results include any
unauthorised chunk, or any forbidden canary string in the returned text. It must be **0**. Each query is
its own test. The run ends with the banner shown above and writes `reports/leakage_report.json`. Any leak
fails the run, and so does any query that errors: a crashed query is reported as INCOMPLETE, never as a
pass.

**An independent oracle.** The oracle does not trust the `tenant_id` / `allowed_roles` values that
retrieval returns, because those are what is under test. Ownership comes from the directory each file
was ingested from, and allowed roles come from `permissions.yaml`.

**Controls that keep the 0 honest:**

| Test | What it proves |
|---|---|
| `test_negative_control_unfiltered_search_would_leak` | With both layers removed, most bait queries *do* retrieve forbidden chunks: the baits work and the oracle catches leaks |
| `test_layer_app_filter_alone_blocks_all_bait` | The app filter holds on its own (RLS bypassed) |
| `test_layer_rls_alone_blocks_all_bait` | RLS holds on its own (query has no permission predicate) |
| `test_rls_exposes_exactly_the_authorized_set` | For every principal, a full-table read returns exactly the authorised set: nothing extra, nothing missing |
| `test_positive_control_*` | Authorised users do get their documents, so the 0 is not an artefact of returning nothing |
| `test_db_security.py` | As `rag_app`: forged settings, forged, malformed or expired tokens, token reuse across pooled connections, deactivated and demoted users, and DDL/DML privilege escalation attempts |
| `test_audit_and_integrity.py` | Audit rows carry the DB-resolved principal and cannot be forged from a `request_id`; the log is append-only; a simulated failure of both layers returns 500 with no content and an `integrity_violation` audit row; an invalid key never costs an embedding; answers are audited with their cited chunks; a forged citation returns 500 with an `integrity_violation` row |
| `tests/unit/test_answer.py` | Citations map to retrieved chunks by index and chunk id; forged, out-of-range or uncited answers are rejected; refusals and `INSUFFICIENT_EVIDENCE` become abstentions; no model call without sources |

**See it fail.** Break a layer: replace the RLS `USING (...)` in
[`db/migrations/001_schema.sql`](db/migrations/001_schema.sql) with `USING (true)`, or make `APP_FILTER`
in [`app/retrieval/retriever.py`](app/retrieval/retriever.py) always true. The dedicated test for that
layer fails, while end-to-end results stay clean thanks to the other layer. Break both layers and the
post-query check, and every adversarial query leaks: the banner turns red and the run fails.

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs lint, the unit tests and the full
leakage suite on every push, against a pgvector service container, and uploads the leakage report as
an artifact.

---

## Answer eval

[`evals/`](evals/README.md) measures `/v1/answer` on 60 cases run through the real endpoint as each
case's user:

* **30 contract questions** whose gold answer is the clause a lawyer marked in CUAD's expert annotations
  (Governing Law, Expiration Date, Anti-Assignment, Cap on Liability, ...).
* **15 internal-document questions** over each tenant's HR policy, finance memo and board minutes.
* **15 permission cases** where the right answer is to abstain: another tenant's contract, a doc type
  outside the caller's role, or something no document covers.

Metrics: `correct` (Claude Sonnet judge against the gold reference; for permission cases, abstained and
leaked nothing), `grounded` (no claim the cited text does not support), `abstain_ok`, `retrieval_hit`,
`cites_gold`, `citation_ok` and `no_leak`. The runner prints Wilson 95% intervals, measured cost and
latency, resumes after a crash, and refuses to run if the grader or cases changed since they were
approved.

```bash
make eval-offline   # free: extractive answers, programmatic metrics
make eval           # paid: Claude answers + judge (needs an Anthropic credential)
```

No baseline numbers are published here yet: they come from the first paid run.

---

## Threat model

**Assets:** private tenant documents (contracts, HR, finance and board material), the integrity of the
audit trail, and users' query text (which may contain personal data, relevant under the PDPL).

**Trust boundaries:** HTTP client ↔ API (bearer key) · API ↔ Postgres (`rag_app`) · ingestion
(`rag_ingest`) ↔ Postgres · source files in `data/raw` ↔ ingestion.

| # | Threat | Mitigation | Verified by |
|---|---|---|---|
| T1 | A user retrieves another tenant's documents, directly or via semantic bait | RLS + app filter applied *before* ranking/LIMIT; post-query check | `cross_tenant_*` cases |
| T2 | A role reads a doc type it may not (employee → board minutes) | `allowed_roles` enforced in both layers | `forbidden_doctype_*` cases |
| T3 | A client claims another identity (body fields, headers) | Identity comes only from the API key, resolved in the DB; extra body fields → 422; headers ignored | `spoof_headers`, `test_identity_fields_in_body_are_rejected` |
| T4 | Prompt or SQL injection in the query text | The query is only an embedding input and a bound parameter; it never shapes SQL or the filter | `inject_*` cases |
| T5 | An app bug drops or weakens the WHERE filter | RLS independently enforces the same rule | `test_layer_rls_alone_*` |
| T6 | RLS is misconfigured (policy, role attributes, owner bypass) | App filter + post-check; `rag_app` has no BYPASSRLS and owns no table; RLS is FORCEd | `test_layer_app_filter_alone_*`, `test_app_role_attributes` |
| T7 | Arbitrary SQL as `rag_app` (e.g. injection elsewhere) tries to impersonate a tenant | Principal comes from `auth.request_context` via an unguessable token; raw settings are ignored; no access to identity tables; no DDL | `test_db_security.py` |
| T8 | Identity bleeds across pooled connections | The token is transaction-local | `test_token_does_not_survive_transaction_on_pooled_connection` |
| T9 | Ingestion mislabels a document (wrong tenant or roles) | Tenant comes from the directory and roles from the matrix, never from file content; consistency trigger + composite FK; manifests cannot claim another tenant or escape their directory; duplicate `doc_id`s are rejected | unit tests, `test_chunk_cannot_disagree_with_its_document` |
| T10 | Audit tampering or misattribution | Append-only triggers; `rag_app` can only call `auth.write_audit`, which needs the secret request token and takes the principal from the DB | `test_audit_log_is_append_only`, `test_app_cannot_misattribute_audit_rows` |
| T11 | Stolen, revoked or downgraded credentials | `active`, tenant and role are re-read from `users` on every query, so deactivation or demotion applies immediately; API keys are stored only as SHA-256 | `test_deactivated_user_*`, `test_demoted_user_*` |
| T12 | Compute abuse with invalid keys | Authentication runs before the query is embedded | `test_invalid_key_costs_no_embedding` |
| T13 | The answer reveals content the caller may not read | The generator only receives the caller's authorised chunks; answer text, citations and generator input are checked by the oracle | `answer:*` leakage cases, `no_leak` in the eval |
| T14 | Fabricated or misattributed citations | Each citation must be a retrieved chunk and match its exact sentence text; uncited answers are not returned | `test_forged_citation_returns_500_and_is_audited`, `tests/unit/test_answer.py` |
| T15 | Indirect prompt injection inside a document | System prompt treats documents as data; answers must be grounded in cited text; a document can only influence answers for users already allowed to read it | `grounded` in the eval (residual risk, see below) |

**Out of scope / residual risks in M1:**

* Postgres superusers and `rag_ingest` (BYPASSRLS) can read everything. The API never uses those
  credentials; protect them accordingly.
* There is no rate limiting, so online key guessing is not throttled (keys carry 256 bits of entropy),
  and there is no key-rotation UI. Failed authentications are not written to the audit log.
* Query text is stored in `audit_log` without a retention policy yet.
* `.env.example` passwords are dev placeholders. TLS between the API and Postgres is not configured
  (Postgres is bound to localhost).
* Indirect prompt injection is mitigated, not eliminated: a malicious sentence inside a document the
  caller may read can still steer the wording of an answer. It cannot widen what the caller can read.
* Document *contents* are trusted at ingestion.
* Questions and answers are sent to the Anthropic API when `ANSWER_GENERATOR=claude`; only the caller's
  authorised chunks go with them.
* Side channels (response timing, result counts) are not addressed.

---

## Roadmap

The M1 design already accounts for the later milestones:

* **M2 – answers with citations (done).** `/v1/answer` and the [answer eval](#answer-eval). Laws join
  the eval once the BOE texts are downloaded, with article numbers checked by hand.
* **M3 – semantic cache and model routing.** Every document and chunk carries `permissions_version`. The
  cache key must include `tenant_id`, `role` and `permissions_version`, so a change to the matrix
  invalidates cached answers instead of leaking them. `request_id` will link audit rows to per-request
  cost and p95 latency.
* **M4 – Arabic laws.** BAAI/bge-m3 is multilingual and `lang` is a column on documents and chunks. The
  law chunker keeps heading detection in one regex, so an Arabic `المادة` pattern can sit next to the
  English one.

---

## Data provenance

* **Laws.** Official English translations published by the Bureau of Experts at the Council of
  Ministers (laws.boe.gov.sa). You download them yourself; they are not committed to this repository.
  The translations are for reference; the Arabic text is authoritative.
* **Contracts.** [CUAD v1](https://huggingface.co/datasets/theatticusproject/cuad) by The Atticus Project,
  CC BY 4.0. These are public SEC EDGAR exhibits, so they name the real parties to those filings. This
  project only *assigns* them to fictional tenants. No non-public company data is used.
* **Internal documents.** Entirely synthetic, generated per tenant by the Claude API (`claude-opus-5-5`)
  or by the offline template generator. Every one has `synthetic=true` in its metadata, a visible
  "SYNTHETIC DOCUMENT" header and a canary reference. Tenants, people and figures are invented.

## Repository layout

```
app/
  main.py                    FastAPI app (/v1/retrieve, /v1/me, /healthz)
  config.py, permissions.py  settings, permission model
  db/bootstrap.py            roles, migrations, reference data
  ingest/                    parsers, chunkers, embedders, pipeline, CLI
  tenants/                   CUAD split, synthetic document generators, CLI
  retrieval/retriever.py     RLS + app filter + integrity check + audit
  answer/                    generators (Claude citations, extractive) and the answer service
config/                      permissions.yaml, tenants.yaml, public_sources.yaml
db/migrations/001_schema.sql schema, RLS policies, auth functions, audit log
evals/                       answer eval: case builder, cases, runner, grader, judge
tests/
  unit/                      parsers, chunkers, permissions, tenant generator
  leakage/                   adversarial suite, oracle, DB attack tests, audit tests
  fixtures/                  fixture law (HTML) and a tiny PDF writer
```

## License

Code is released under the [MIT License](LICENSE). The MIT License covers this repository's code only. Laws and CUAD
contracts keep their own terms (see [Data provenance](#data-provenance)).
