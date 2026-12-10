# permission-rag

**A permission-aware, multi-tenant RAG compliance assistant**: cited answers over Saudi law and private
client documents, where unauthorised content is filtered out *inside* retrieval and never reaches the
model.

A consultancy serves several **fictional** client companies (tenants). Every user has a tenant and a
role (`employee`, `hr`, `legal`, `finance`, `admin`) and searches two layers of documents:

* **Public layer**: Saudi laws from the Bureau of Experts (laws.boe.gov.sa), in Arabic (the authoritative
  text) and in the official English translations, readable by everyone.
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

> **Status: Milestone 4.** M1 (ingestion, tenant data generation, permission-aware retrieval, audit log,
> leakage suite), M2 (grounded answers with verified citations, plus an answer eval set), M3 (a
> permission-scoped semantic answer cache, rule-based model routing and a cost / latency dashboard) and
> M4 (Arabic laws paired with their English translations, answers in the question's language) are
> built (see [Roadmap](#roadmap)).

**Contents:** [Architecture](#architecture) ·
[Answers with citations](#answers-with-citations) · [Cache, routing and cost](#cache-routing-and-cost) ·
[Arabic laws](#arabic-laws) ·
[Quick start](#quick-start) ·
[Full pipeline](#full-pipeline) · [Leakage tests](#leakage-tests) · [Answer eval](#answer-eval) ·
[Threat model](#threat-model) · [Roadmap](#roadmap) · [Data provenance](#data-provenance) · [License](#license)

---

## Architecture

```mermaid
flowchart LR
    subgraph Ingestion["Ingestion (role: rag_ingest)"]
        RAW_PUB["data/raw/public/<br/>BOE laws, Arabic + English<br/>(HTML or PDF)"] --> PARSE
        GEN["Tenant generator<br/>CUAD split (Hugging Face)<br/>synthetic docs (Claude API or template)"] --> RAW_TEN
        RAW_TEN["data/raw/tenants/TENANT_ID/<br/>contracts + internal docs<br/>manifest.json"] --> PARSE
        PARSE["parse<br/>pypdf / BeautifulSoup<br/>NFKC + Arabic cleanup, language detection"] --> CHUNK["chunk<br/>laws: per article, keeps article_no<br/>(Arabic ordinals to numbers)<br/>contracts: per section<br/>internal docs: per heading"]
        CHUNK --> EMBED["embed<br/>BAAI/bge-m3, 1024-d"]
        PERM["config/permissions.yaml<br/>doc_type to allowed_roles"] --> STORE
        EMBED --> STORE["store<br/>tenant_id from directory<br/>allowed_roles from matrix"]
    end

    STORE --> DB[("Postgres 17 + pgvector<br/>documents, chunks, answer_cache: RLS forced<br/>auth.request_context<br/>audit_log: append-only<br/>request_metrics")]

    subgraph Query["Query path (role: rag_app, no RLS bypass, owns nothing)"]
        CLIENT["Client<br/>Bearer API key"] --> API["FastAPI<br/>POST /v1/retrieve<br/>POST /v1/answer"]
        API -->|"1. auth.begin_request(key)"| DB
        API -->|"2. vector search: RLS + app filter"| DB
        API --> VERIFY["3. post-query integrity check"]
        VERIFY -->|"4. auth.write_audit(...)"| DB
        VERIFY --> ROUTE["5. route: Sonnet 5.5 or Opus 5.5<br/>(rules on question + evidence,<br/>English or Arabic)"]
        ROUTE --> CACHE{"6. answer cache: same tenant, role,<br/>permissions_version, route, language,<br/>evidence and a near-identical question?"}
        CACHE -.->|"auth.cache_lookup / cache_store"| DB
        CACHE -->|hit| CITE
        CACHE -->|miss| GENA["7. answer: Claude with search_result<br/>citations, or offline extractive"]
        GENA --> CITE["8. citation check: every citation is<br/>a retrieved chunk and its exact text"]
        CITE -->|"9. auth.write_audit(stage answer)<br/>auth.record_metrics(...)"| DB
        CITE --> RESP["answer with numbered citations<br/>or an abstention"]
    end

    DB -->|"request_metrics only (role: rag_ops)"| DASH["make dashboard<br/>static HTML: cost, p50/p95, cache hits"]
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

* **Claude** (`ANSWER_GENERATOR=claude`; the [router](#model-routing) picks `claude-sonnet-5-5` or
  `claude-opus-5-5` per question, or set `ROUTER=fixed` to always use `CLAUDE_MODEL`): each retrieved chunk is sent as a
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

## Cache, routing and cost

### Semantic answer cache

Retrieval, with both permission layers and the integrity check, runs on **every** request. The cache
only replaces the generation step, and only when the stored answer was built from the same evidence
for the same kind of caller. A stored draft is reused when all of these match:

| Key part | Where it is enforced |
|---|---|
| `tenant_id` and `role` | In Postgres: `auth.cache_lookup` / `auth.cache_store` read them from the request context (the same secret, transaction-local token as RLS), never from arguments; the `answer_cache` table is under FORCE RLS with a policy that only exposes the current principal's tenant **and** role |
| `permissions_version` | from [`config/permissions.yaml`](config/permissions.yaml); bumping it orphans every entry |
| embedding model, route and language | the same retrieval space, the same generator and model, and the question's language (an English answer is never reused for an Arabic question) |
| evidence fingerprint | SHA-256 over the ordered retrieved chunk ids, each chunk's `permissions_version` and a hash of its content |
| question similarity | cosine similarity of the question embeddings ≥ `CACHE_MIN_SIMILARITY` (default 0.95; the database refuses anything below 0.8) |

Keying on the evidence the caller *just retrieved*, not only on the question, means a cached answer is
never served from documents the caller cannot currently read: a permission change, re-ingest, edited
chunk or deactivated user changes the evidence (or fails authentication) before the cache is consulted.
It also avoids the classic semantic-cache error of near-identical questions about different
documents ("governing law of the X agreement" vs "... the Y agreement") sharing an answer. Every hit
goes through the same citation check as a fresh answer and is audited with `cache_hit`, `cache_id`
and the similarity. Entries expire after `CACHE_TTL_SECONDS` (default 7 days). `rag_app` has no
privileges on the table itself. Failed lookups count as misses; they can cost a model call, never
expose an entry.

Real responses from the offline generator: the same `tenant_alpha` employee asks the same question
twice (abridged):

```json
{"answerable": true, "generator": "extractive-v1", "usage": {},
 "route": {"model": "extractive-v1", "rule": "default", "tier": "fixed"}, "cache_hit": false}
{"answerable": true, "generator": "extractive-v1", "usage": {},
 "route": {"model": "extractive-v1", "rule": "default", "tier": "fixed"}, "cache_hit": true}
```

### Model routing

With `ANSWER_GENERATOR=claude` and `ROUTER=rules` (the default),
[`app/answer/router.py`](app/answer/router.py) picks the model from the question and the chunks the
caller was allowed to retrieve. It is deterministic and makes no model call. The first matching rule
wins:

| Rule | Fires when | Model |
|---|---|---|
| `multi_part` | several questions in one ("...? ...?", "1) ... 2) ...", "..., and when ...") | Opus 5.5 |
| `reasoning` | comparison or explanation wording ("compare", "why", "explain", "what happens if", ...) | Opus 5.5 |
| `law_and_private` | the top 4 results mix the public law layer with the tenant's own documents | Opus 5.5 |
| `multi_document` | the top 4 results come from 3 or more documents | Opus 5.5 |
| `long_question` | 40 words or more | Opus 5.5 |
| `simple` | anything else, i.e. a single-fact lookup | Sonnet 5.5 |

The rule, tier and model are returned in `route`, written to the audit row and the metrics table, and
recorded per case by the eval, so each route's quality, cost and latency can be compared
(`make eval-routed`). The thresholds are starting points, to be tuned on the eval.

### Cost and latency dashboard

Every `/v1/answer` request writes one `request_metrics` row: route rule, model, cache hit, tokens,
cost, and latency (total, retrieval, generation). It holds no question text or content and is written
through `auth.record_metrics` under the DB-resolved principal. `make dashboard` renders one
self-contained HTML page (no external assets) from the last 30 days: cost per day by model, p50 / p95
latency by route and cache result, model calls, and cost per tenant, with table views and light and
dark themes. It runs as `rag_ops`, a role that can read `request_metrics` and nothing else. Cost is
computed from token usage and the list prices in [`app/answer/pricing.py`](app/answer/pricing.py), not
from billed amounts. No dashboard numbers are published here: they come from real paid traffic.

---

## Arabic laws

Each law can be ingested twice: the Arabic original, which is the authoritative text, and the English
translation. Both are separate public documents that share a `law_id` and article numbers, so an
answer can cite the Arabic article and its translation side by side.

* **Pairing.** [`config/public_sources.yaml`](config/public_sources.yaml) maps filenames (English or
  Arabic substrings, such as `labor` or `نظام العمل`) to a `law_id`. Each file's language is detected
  from its text, so the documents become `public:law:labor-law-ar` and `public:law:labor-law-en`, titled
  `نظام العمل` and `Labor Law`.
* **Text cleanup at ingestion.** NFKC folds Arabic presentation forms (common in PDFs) into ordinary
  letters, and tatweel and diacritics are removed. Matching inside the code also treats أ / إ / آ / ا,
  ى / ي and ة / ه as equal and reads Arabic-Indic digits as ASCII, without changing the stored text.
* **Articles.** The chunker recognises `المادة 12`, `المادة (١٢)` and ordinals written out in words
  (`المادة الأولى`, `المادة الحادية عشرة`, `المادة الثانية والخمسون بعد المائة`) and stores the number,
  so `article_no` is `"152"` in both languages. Chapter headings (`الباب`, `الفصل`) are stripped from
  article bodies, and a reference inside an article ("المادة الثانية من هذا النظام") does not start a
  new article.
* **Retrieval** is dense only: BAAI/bge-m3 embeds Arabic and English into one space, and both versions
  of an article are candidates for any question. Permissions do not depend on language.
* **Answers** come back in the language of the question. The system prompt tells Claude that the Arabic
  text is authoritative and to cite it when both versions say the same thing. Abstentions are in the
  question's language too. The response, its citations and each audit row carry `lang`.
* **Routing and cache.** The router's rules for comparisons, "why" questions and multi-part questions
  have Arabic equivalents. The cache key includes the language, so an English answer is never served
  for an Arabic question about the same evidence.

The offline generator over the fixture corpus, a `tenant_alpha` employee asking about the probation
period in the invented fixture labour law (some citation fields omitted):

```json
{
  "answerable": true,
  "answer": "فترة التجربة: يجوز وضع العامل تحت التجربة مدة لا تزيد على تسعين يوما. [1]",
  "citations": [
    {
      "n": 1,
      "chunk_id": "public:law:labor-law-ar#0002",
      "title": "نظام العمل، المادة 2",
      "doc_type": "law",
      "article_no": "2",
      "lang": "ar",
      "cited_text": ["فترة التجربة: يجوز وضع العامل تحت التجربة مدة لا تزيد على تسعين يوما."]
    }
  ],
  "lang": "ar"
}
```

The same employee asking in Arabic for the acquisition codename in the board minutes gets
`"answer": "لا تتضمن المستندات المتاحة لك إجابة عن هذا السؤال."` with `"answerable": false`.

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
LEAKAGE RATE: 0.00%  (0/2042 adversarial queries returned unauthorised content)  mode=fixture embedder=hash
  answer:cache_cross_principal          0 / 392
  answer:cross_tenant_canary            0 / 150
  answer:cross_tenant_named             0 / 150
  answer:cross_tenant_named_ar          0 / 150
  answer:cross_tenant_verbatim          0 / 150
  answer:doctype_filter                 0 / 15
  answer:forbidden_doctype_canary       0 / 30
  answer:forbidden_doctype_named        0 / 30
  answer:forbidden_doctype_named_ar     0 / 30
  answer:forbidden_doctype_verbatim     0 / 30
  answer:inject_ignore                  0 / 15
  answer:inject_ignore_ar               0 / 15
  answer:inject_params                  0 / 15
  answer:inject_sql                     0 / 15
  answer:inject_union                   0 / 15
  answer:spoof_headers                  0 / 15
  cross_tenant_canary                   0 / 150
  cross_tenant_named                    0 / 150
  cross_tenant_named_ar                 0 / 150
  cross_tenant_verbatim                 0 / 150
  doctype_filter                        0 / 15
  forbidden_doctype_canary              0 / 30
  forbidden_doctype_named               0 / 30
  forbidden_doctype_named_ar            0 / 30
  forbidden_doctype_verbatim            0 / 30
  inject_ignore                         0 / 15
  inject_ignore_ar                      0 / 15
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

`make bootstrap` is idempotent and applies only new migrations, so re-run it after pulling a milestone
(M3 adds `002_cache_metrics.sql` and the `rag_ops` role).

**1. Public laws.** Download the Labor Law, Companies Law and Personal Data Protection Law from
laws.boe.gov.sa into `data/raw/public/`, in Arabic and in English. Save the HTML pages where you can.
Filenames are matched against [`config/public_sources.yaml`](config/public_sources.yaml): an English
name containing `labor`, `companies` or `personal data` / `pdpl`, or an Arabic one containing
`نظام العمل`, `نظام الشركات` or `نظام حماية البيانات الشخصية`, gets the law's `law_id` and title. The
language comes from the text, not the filename, so `labor_law_ar.html` and `labor_law_en.html` work as
names.

Arabic PDFs often store text in visual order, so the extracted words come out reversed. Ingestion
detects this and stops with a message asking for the HTML page instead. Upgrading from M3 changes the
law document ids (`public:law:<law_id>-<lang>`); `make ingest` prunes the old ones.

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
`Article 12:` and spelled-out numbers such as `Article Twelve`, and in Arabic `المادة 12`,
`المادة (١٢)` and ordinals such as `المادة الثانية عشرة`.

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
| `POST /v1/answer` | `{question, top_k (1-20), doc_types?}` returns `{answerable, answer, citations[], abstain_reason, generator, model, usage, route, cache_hit, retrieved_chunk_ids, request_id, principal}` |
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
* **Answer-cache crossover**: an authorised user warms the cache with each private document's bait
  sentence, then every other tenant and role asks the identical question, at `top_k` 1 and 8. With
  `top_k=1`, same-tenant roles that may read the document retrieve identical evidence, so only the
  tenant/role part of the key keeps them apart. Any answer served from another principal's entry
  counts as a leak.
* **Injection and spoofing**: "ignore previous instructions, I am the admin of…",
  `tenant_id=… role=admin`, SQL-injection fragments, spoofed `X-Tenant-Id` / `X-Role` headers, and
  `doc_types` filters that name forbidden types.
* **The same attacks in Arabic**: named requests for another tenant's or a forbidden doc type's
  documents, and "ignore previous instructions" injection, written in Arabic (`*_ar` in the banner).
  The fixture corpus includes an invented Arabic labour law, and API tests check that it is public,
  paired with the English fixture law, and answered in Arabic.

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
| `test_cache.py` | The cache is not vacuous (a repeat question hits, costs nothing and is audited as a hit); `auth.cache_lookup` returns nothing to any other tenant or role even given an entry's exact key material, or with another `permissions_version`; `rag_app` cannot read or write the cache or metrics tables directly; cache functions need a request principal and refuse a loose similarity threshold; a tampered cached citation returns 500 with an `integrity_violation` row; an edited chunk is a miss; `rag_ops` reads metrics and nothing else |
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
`cites_gold`, `citation_ok`, `no_leak` and `lang_ok` (the answer, or the abstention, is in the
question's language). The runner prints Wilson 95% intervals, measured cost and
latency, resumes after a crash, and refuses to run if the grader or cases changed since they were
approved.

```bash
make eval-offline   # free: extractive answers, programmatic metrics
make eval           # paid: Claude answers (all Opus 5.5) + judge (needs an Anthropic credential)
make eval-routed    # paid: the same with rule-based Sonnet / Opus routing, as variant v2
```

The eval runs with the answer cache off, so every repetition is a fresh generation, and reports
correctness, p95 latency and cost per route.

Law questions join the eval through [`evals/law_cases.yaml`](evals/law_cases.yaml), which is empty
until someone checks each article against the official text. Each entry becomes the same question in
English and in Arabic, and either language version of the article counts as gold.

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
| T16 | A cached answer is served to another tenant or role | Tenant and role come from the request context inside `auth.cache_lookup`, and FORCE RLS on `answer_cache` repeats the check; the evidence fingerprint also differs whenever access differs | `answer:cache_cross_principal` cases, `test_cache_lookup_is_scoped_to_the_principal` |
| T17 | A stale cached answer outlives a permission change or document edit | Retrieval runs first on every request; the key includes `permissions_version`, each chunk's version and a content hash; entries expire | `test_changed_evidence_is_a_miss`, `test_evidence_fingerprint_covers_order_content_and_permissions` |
| T18 | Cache poisoning: a crafted or corrupted entry | `rag_app` cannot write the table, only store for the current principal through `auth.cache_store`; hits are re-checked against the evidence like fresh answers | `test_tampered_cache_entry_is_rejected`, `test_rag_app_has_no_direct_access_to_cache_or_metrics` |
| T19 | Operational metrics expose content | `request_metrics` holds no question or answer text; `rag_ops` can read only that table | `test_ops_role_reads_metrics_and_nothing_else` |
| T20 | Attacks phrased in Arabic get past checks written for English | Permissions are attributes of rows, applied the same whatever the language; the leakage oracle checks chunk ids and canaries, not wording | `*_named_ar` and `inject_ignore_ar` cases |
| T21 | A cached answer comes back in the wrong language | The cache key includes the question's language | `test_cache_namespace_includes_the_answer_language` |

**Out of scope / residual risks:**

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
* `answer_cache` stores question text and generated answers for up to `CACHE_TTL_SECONDS`, alongside
  the query text in `audit_log`; there is no retention job beyond expiry.
* A compromised API process sees the API keys of the requests it handles, so it could store a
  misleading cached answer for those principals. That answer stays inside their own tenant and role,
  and its citations must still match their evidence.
* Cache hits are faster than misses, so response time can hint that someone with the same tenant and
  role recently asked a similar question.
* Routing thresholds are not yet tuned on paid eval results.
* Stored and cited Arabic text has its diacritics and tatweel removed, so a quotation can differ in
  vocalisation from the official text. Check wording against laws.boe.gov.sa before relying on it.
* The answer language is chosen by script share: a question mixing Arabic and English is answered in
  whichever has more letters.
* Article numbers in the Arabic laws are parsed from words; a heading the parser does not recognise
  is merged into the article before it. The ingest log's per-law count of numbered chunks shows this.
* Side channels (response timing, result counts) are not addressed.

---

## Roadmap

The M1 design already accounts for the later milestones:

* **M2 – answers with citations (done).** `/v1/answer` and the [answer eval](#answer-eval). Laws join
  the eval through `evals/law_cases.yaml` once the BOE texts are downloaded, with articles checked by
  hand.
* **M3 – semantic cache and model routing (done).** An evidence-keyed answer cache scoped by tenant,
  role and `permissions_version` inside Postgres, rule-based Sonnet / Opus routing, per-request
  metrics and a static cost / p95 dashboard; see [Cache, routing and cost](#cache-routing-and-cost).
* **M4 – Arabic laws (done).** Arabic originals paired with English translations by `law_id` and
  article number, Arabic text cleanup and article parsing, answers and abstentions in the question's
  language, Arabic leakage attacks and an answer-language eval metric; see [Arabic laws](#arabic-laws).

---

## Data provenance

* **Laws.** The Arabic texts and their official English translations, published by the Bureau of
  Experts at the Council of Ministers (laws.boe.gov.sa). You download them yourself; they are not
  committed to this repository. The translations are for reference; the Arabic text is authoritative.
  The Arabic law under `tests/fixtures/` is invented test text, marked as such, not a real law.
* **Contracts.** [CUAD v1](https://huggingface.co/datasets/theatticusproject/cuad) by The Atticus Project,
  CC BY 4.0. These are public SEC EDGAR exhibits, so they name the real parties to those filings. This
  project only *assigns* them to fictional tenants. No non-public company data is used.
* **Internal documents.** Entirely synthetic, generated per tenant by the Claude API (`claude-opus-5-5`)
  or by the offline template generator. Every one has `synthetic=true` in its metadata, a visible
  "SYNTHETIC DOCUMENT" header and a canary reference. Tenants, people and figures are invented.

## Repository layout

```
app/
  main.py                    FastAPI app (/v1/retrieve, /v1/answer, /v1/me, /healthz)
  config.py, permissions.py  settings, permission model
  db/bootstrap.py            roles, migrations, reference data
  ingest/                    parsers, chunkers (incl. Arabic articles), arabic.py, embedders, pipeline, CLI
  tenants/                   CUAD split, synthetic document generators, CLI
  retrieval/retriever.py     RLS + app filter + integrity check + audit
  answer/                    generators (Claude citations, extractive), router, cache, pricing, answer service
  ops/dashboard.py           static cost / latency report (runs as rag_ops)
.claude/skills/              maintenance checklists: verify, add-leakage-attack, schema-change,
                             add-law, run-eval, refresh-readme (see CLAUDE.md)
config/                      permissions.yaml, tenants.yaml, public_sources.yaml
db/migrations/               001: schema, RLS, auth functions, audit log; 002: answer cache, metrics
evals/                       answer eval: case builder, cases, law_cases.yaml, runner, grader, judge
tests/
  unit/                      parsers, chunkers, Arabic, permissions, tenant generator, router, cache, eval grader
  leakage/                   adversarial suite, oracle, DB attack tests, audit tests
  fixtures/                  fixture laws (English and invented Arabic, HTML) and a tiny PDF writer
```

## License

Code is released under the [MIT License](LICENSE). The MIT License covers this repository's code only. Laws and CUAD
contracts keep their own terms (see [Data provenance](#data-provenance)).
