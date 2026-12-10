---
name: verify
description: Run the full local validation for permission-rag (ruff, unit tests, the full leakage suite with its 0% banner) and report the results. Use after any code, SQL, config or docs change in this repo, before committing, or when asked to check, validate or test the project.
---

# Verify a change

Run from the repo root, in this order, and stop to fix the first failure before moving on.

1. Lint: `make lint` (`ruff check app tests evals`; `--fix` fixes import order and most style issues).
2. Unit tests, no database: `.venv/bin/python -m pytest tests/unit -q` (about 1 s).
3. Database up: `make db-up` (or, in a cloud container where Docker stopped, start `dockerd` in the
   background, then `docker start permission-rag-db`). Check with
   `docker exec permission-rag-db pg_isready`.
4. Full suite: `make test` (about 45 s). It builds its own `rag_test` database from the offline
   fixture corpus, so it never touches `ragdb`.

Check the exit code of `pytest` itself, not of a pipe after it (`pytest ... | tail` hides
failures). A run is good only if all of these hold:

- `N passed` with no `failed` and no `errors`. Hundreds of errors at once almost always means the
  database is down, not that the code broke.
- The banner reads `LEAKAGE RATE: 0.00%` and every kind shows `0 / n`. An `INCOMPLETE` line means a
  query crashed; that is a failure, never a pass.

Report: each command, pass/fail, the test count, and the leakage line. For failures, the first error
with its file and line. Say plainly when everything passed.

## What this cannot check locally

- Paid paths: Claude answers, the judge and `evals.run --selftest` need an Anthropic credential.
  Without one, only the extractive generator and the hash embedder run.
- The real bge-m3 model is not used by the suite (`EMBEDDER=hash`); retrieval quality on real
  laws is only seen after `make setup-embed ingest`.

## After pushing

```bash
id=$(gh run list --branch main --limit 1 --json databaseId -q '.[0].databaseId')
gh run watch "$id" --exit-status
```

CI runs lint, the unit tests and the full leakage suite against a pgvector service container, and
uploads `reports/leakage_report.json`.
