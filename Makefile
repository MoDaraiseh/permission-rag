PY ?= .venv/bin/python

.PHONY: setup setup-embed db-up db-down bootstrap generate users ingest api test test-leakage test-live stats

setup:            ## core deps (tests, API with EMBEDDER=hash)
	python3.11 -m venv .venv && $(PY) -m pip install -r requirements.txt
setup-embed:      ## + torch / sentence-transformers for BAAI/bge-m3
	$(PY) -m pip install -r requirements-embed.txt
db-up:
	docker compose up -d --wait db
db-down:
	docker compose down
bootstrap:        ## roles + schema + RLS + reference data
	$(PY) -m app.db.bootstrap
generate:         ## CUAD split + synthetic docs (Claude if ANTHROPIC_API_KEY is set, else template)
	$(PY) -m app.tenants.cli generate
users:            ## one user per tenant x role; keys -> .secrets/dev_api_keys.json
	$(PY) -m app.tenants.cli seed-users
ingest:           ## parse -> chunk -> embed -> store, public laws + all tenants
	$(PY) -m app.ingest.cli all
stats:
	$(PY) -m app.ingest.cli stats
api:
	.venv/bin/uvicorn app.main:app --port 8000
test:             ## everything (needs db-up); builds its own rag_test database
	$(PY) -m pytest
test-leakage:     ## only the permission/leakage suite
	$(PY) -m pytest -m leakage
test-live:        ## leakage suite against the main DB + real corpus
	$(PY) -m pytest -m leakage --live
