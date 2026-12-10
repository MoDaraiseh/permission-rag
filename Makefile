PY ?= .venv/bin/python

.PHONY: help setup setup-embed db-up db-down bootstrap generate users ingest stats api lint test test-leakage test-live \
        eval-cases eval eval-routed eval-offline dashboard

help:             ## list targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'
setup:            ## venv + pinned runtime, test and lint deps
	python3.11 -m venv .venv && $(PY) -m pip install -r requirements-dev.txt
setup-embed:      ## + torch / sentence-transformers for BAAI/bge-m3
	$(PY) -m pip install -r requirements-embed.txt
db-up:            ## start Postgres + pgvector (127.0.0.1:5433)
	docker compose up -d --wait db
db-down:          ## stop Postgres (data volume is kept)
	docker compose down
bootstrap:        ## roles + schema + RLS + reference data
	$(PY) -m app.db.bootstrap
generate:         ## CUAD split + synthetic docs (Claude if ANTHROPIC_API_KEY is set, else template)
	$(PY) -m app.tenants.cli generate
users:            ## one user per tenant x role; keys -> .secrets/dev_api_keys.json
	$(PY) -m app.tenants.cli seed-users
ingest:           ## parse -> chunk -> embed -> store (public laws + all tenants)
	$(PY) -m app.ingest.cli all --prune
stats:            ## chunk counts per tenant / doc type
	$(PY) -m app.ingest.cli stats
api:              ## run the API on :8000
	$(PY) -m uvicorn app.main:app --port 8000
lint:             ## ruff
	$(PY) -m ruff check app tests evals
test:             ## unit + leakage tests (needs db-up; builds its own rag_test database)
	$(PY) -m pytest
test-leakage:     ## only the permission/leakage suite
	$(PY) -m pytest -m leakage
test-live:        ## leakage suite against the main DB + real corpus
	$(PY) -m pytest -m leakage --live
eval-cases:       ## rebuild evals/cases.jsonl + cases.md from CUAD labels and the tenant corpus
	$(PY) -m evals.build_cases
eval:             ## answer eval: Claude answers (all Opus) + Sonnet judge (paid; needs an Anthropic credential)
	$(PY) -m evals.run
eval-routed:      ## same eval with rule-based Sonnet/Opus routing, as variant v2 (paid)
	$(PY) -m evals.run --router rules --variant v2
eval-offline:     ## answer eval with the extractive generator and no judge (free, programmatic metrics)
	$(PY) -m evals.run --generator extractive --no-judge --variant v1
dashboard:        ## cost / latency report from request_metrics (as rag_ops) -> reports/dashboard.html
	$(PY) -m app.ops.dashboard
