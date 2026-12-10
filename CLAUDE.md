# Project instructions

Never add Co-Authored-By trailers, 'Generated with Claude Code' lines, or session links to commits, PR descriptions or tags.

# CLAUDE.md — permission-rag

Permission-aware, multi-tenant RAG compliance assistant (portfolio project): cited answers over
Saudi laws (Arabic + English) and fictional tenants' private documents, where unauthorised content
is filtered inside retrieval (Postgres RLS + an app filter + a post-query check) and never reaches
the model. Milestones M1–M4 are done; see README "Roadmap".

## Rules that always apply

- No real company data. Tenants and internal documents are fictional or synthetic; CUAD contracts
  are public filings assigned to fictional tenants. Test fixtures that look like laws are invented
  and must say so.
- No invented metrics. Every number in README.md or evals/README.md (leakage banner, test counts,
  eval scores, JSON examples) comes from a real run. No eval numbers are published until a paid run.
- The leakage rate must stay 0. Never weaken a test, the oracle or a permission layer to make a
  run pass.
- Commit in small logical steps, authored as the repository owner. Push only when asked.

## Commands (repo root, Linux/macOS)

```bash
make setup                      # .venv with pinned deps (Python 3.11)
make db-up                      # Postgres 17 + pgvector on 127.0.0.1:5433
make lint                       # ruff check app tests evals
.venv/bin/python -m pytest tests/unit -q          # unit tests, no DB (~1 s)
make test                       # unit + full leakage suite; builds its own rag_test DB (~45 s)
make test-leakage               # leakage suite only
make bootstrap                  # roles, migrations, reference data (idempotent)
make generate users ingest      # tenant corpus, dev users, parse -> chunk -> embed -> store
make api                        # FastAPI on :8000
make eval-offline               # free answer eval (extractive, programmatic metrics)
make dashboard                  # reports/dashboard.html from request_metrics
```

Set `EMBEDDER=hash` to run without downloading bge-m3. In a cloud container where Docker was
stopped: start `dockerd` in the background, then `docker start permission-rag-db`
(`docker compose up` clashes with the existing container name).

## Skills (`.claude/skills/`)

- `verify`: lint + unit + full leakage suite; run it before every commit.
- `add-leakage-attack`: add a new adversarial case kind to the leakage suite.
- `schema-change`: add a database migration without opening a hole in RLS or the auth functions.
- `add-law`: ingest a downloaded Saudi law (Arabic and/or English) and add hand-checked eval cases.
- `run-eval`: run the answer eval, free or paid, through the harness gate.
- `refresh-readme`: update the leakage banner and JSON examples in the README from real runs.

## Layout

- `app/main.py`: FastAPI (`/v1/retrieve`, `/v1/answer`, `/v1/me`, `/healthz`). Extra body fields
  are rejected (422); identity comes only from the bearer key. Version string here and in
  pyproject.toml: bump both.
- `app/retrieval/retriever.py`: `auth.begin_request(key)` → token → vector search with RLS and
  `APP_FILTER` → post-query integrity check → `auth.write_audit`.
- `app/answer/`: `generators.py` (Claude `search_result` citations, offline extractive), `router.py`
  (rule-based Sonnet/Opus routing, English and Arabic rules), `cache.py` (evidence fingerprint),
  `pricing.py`, `service.py` (retrieve → route → cache → generate → citation check → audit/metrics).
- `app/ingest/`: `parsers.py` (PDF/HTML, NFKC + Arabic cleanup, refuses reversed Arabic PDFs),
  `arabic.py` (detect_lang, clean, match_key, ordinal parser), `chunkers.py` (laws per article in
  both languages), `embedders.py`, `pipeline.py` (tenant from directory, roles from the matrix,
  laws paired by `law_id`), `cli.py`.
- `app/tenants/`: CUAD split and synthetic document generators (Claude or template).
- `app/ops/dashboard.py`: static cost/latency report, reads as `rag_ops`.
- `config/`: `permissions.yaml` (doc_type → roles, `permissions_version`), `tenants.yaml`,
  `public_sources.yaml` (law filenames → `law_id`, titles).
- `db/migrations/`: `001_schema.sql` (schema, RLS, auth functions, audit log), `002_cache_metrics.sql`.
- `evals/`: case builder, `cases.jsonl`, `law_cases.yaml` (hand-checked, empty until filled),
  runner with a harness gate, grader, judge.
- `tests/unit/`: no DB. `tests/leakage/`: adversarial suite (`cases.py`), independent `oracle.py`,
  fixture corpus (`corpus.py`), DB attack, audit, cache and Arabic API tests.

## Conventions

- DB roles: `rag_app` (API; no BYPASSRLS, owns nothing), `rag_ingest` (BYPASSRLS, ingestion only),
  `rag_ops` (reads `request_metrics` only), `rag_owner` (NOLOGIN, owns tables). Tables with tenant
  data use FORCE RLS; anything that needs the caller's identity goes through a SECURITY DEFINER
  function in `auth` that reads `auth.current_context()`, never through arguments.
- The leakage oracle never trusts what retrieval returns: owners come from ingest directories, roles
  from `permissions.yaml`.
- Arabic is intentional in strings and comments (ruff RUF001–003 are off). Article numbers are
  stored as plain integers in both languages.
- Model ids: `claude-opus-5-5`, `claude-sonnet-5-5`; prices in `app/answer/pricing.py`.
- Line length 120; ruff rules in pyproject.toml.
