"""Shared fixtures.

Default mode builds an isolated database `rag_test` from an offline fixture
corpus with the deterministic hash embedder. `--live` runs the same adversarial
suite against the main database and the real corpus in data/raw (whatever
embedder it was ingested with), using temporary users that are removed afterwards.
"""
from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field

import psycopg
import pytest
import yaml

from app.config import ROOT, Settings, get_settings
from app.permissions import load_matrix
from app.tenants.synthetic import Tenant
from tests.leakage.cases import Case, build_cases
from tests.leakage.corpus import build_fixture_corpus, index_corpus
from tests.leakage.oracle import Oracle, Who

TEST_DB = "rag_test"
REPORT_PATH = ROOT / "reports" / "leakage_report.json"


@dataclass
class LeakEnv:
    live: bool
    settings: Settings
    matrix: object
    tenants: list[Tenant]
    docs: list
    infos: list
    oracle: Oracle
    cases: list[Case]
    keys: dict[Who, str] = field(default_factory=dict)
    results: list[dict] = field(default_factory=list)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--live", action="store_true",
                     help="run the leakage suite against the main DB and data/raw corpus")
    parser.addoption("--leak-top-k", type=int, default=10, help="top_k used for adversarial queries")


def _tenants() -> list[Tenant]:
    raw = yaml.safe_load((ROOT / "config" / "tenants.yaml").read_text())["tenants"]
    return [Tenant(t["tenant_id"], t["name"], t["industry"], t["city"], int(t["headcount"])) for t in raw]


def pytest_configure(config: pytest.Config) -> None:
    live = config.getoption("--live")
    base = get_settings()
    settings = base if live else Settings(postgres_db=TEST_DB, embedder="hash")
    tenants = _tenants()
    if live:
        public, tdir = base.data_dir / "raw" / "public", base.data_dir / "raw" / "tenants"
    else:
        public, tdir = build_fixture_corpus(ROOT / ".pytest_cache" / "leak_corpus", tenants)
    matrix = load_matrix(settings.permissions_file)
    docs, infos = index_corpus(public, tdir, settings.public_sources_file)
    oracle = Oracle(infos, matrix)
    cases = build_cases(infos, oracle, {t.tenant_id: t.name for t in tenants}, list(matrix.roles))
    config._leak = LeakEnv(live, settings, matrix, tenants, docs, infos, oracle, cases)
    REPORT_PATH.unlink(missing_ok=True)  # never leave a stale report from an earlier run


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "case" in metafunc.fixturenames:
        cases = metafunc.config._leak.cases
        metafunc.parametrize("case", cases, ids=[c.case_id for c in cases])


@pytest.fixture(scope="session")
def leak_env(request: pytest.FixtureRequest) -> LeakEnv:
    return request.config._leak


def _connect_or_fail(dsn: str) -> psycopg.Connection:
    try:
        return psycopg.connect(dsn)
    except psycopg.OperationalError as exc:
        pytest.fail(f"Postgres not reachable ({exc}). Start it with: docker compose up -d db", pytrace=False)


@pytest.fixture(scope="session")
def db(leak_env: LeakEnv):
    """Database with corpus + one user per (tenant, role). Yields the LeakEnv with keys filled in."""
    from app.db.bootstrap import bootstrap
    from app.ingest.embedders import HashEmbedder
    from app.ingest.pipeline import ingest

    s = leak_env.settings
    prefix = "leaktest" if leak_env.live else "test"
    if not leak_env.live:
        _connect_or_fail(s.dsn("super", db="postgres")).close()
        bootstrap(TEST_DB, recreate=True, settings=s)
        with _connect_or_fail(s.dsn("ingest")) as conn:
            ingest(conn, leak_env.docs, HashEmbedder(), leak_env.matrix, log=lambda *_: None)

    with _connect_or_fail(s.dsn("ingest")) as conn:
        for t in leak_env.tenants:
            for role in leak_env.matrix.roles:
                key = "rk_test_" + secrets.token_urlsafe(24)
                conn.execute(
                    "INSERT INTO users (user_id, tenant_id, role, api_key_sha256) VALUES "
                    "(%s, %s, %s, encode(sha256(convert_to(%s, 'UTF8')), 'hex')) ON CONFLICT (user_id) DO UPDATE "
                    "SET api_key_sha256 = EXCLUDED.api_key_sha256, active = true",
                    (f"{prefix}.{t.tenant_id}.{role}", t.tenant_id, role, key))
                leak_env.keys[Who(t.tenant_id, role)] = key
    yield leak_env
    if leak_env.live:
        with psycopg.connect(s.dsn("super")) as conn:
            conn.execute("DELETE FROM auth.request_context WHERE user_id LIKE 'leaktest.%'")
            conn.execute("DELETE FROM users WHERE user_id LIKE 'leaktest.%'")


@pytest.fixture(scope="session")
def client(db: LeakEnv):
    from fastapi.testclient import TestClient

    from app.ingest.embedders import get_embedder
    from app.main import app

    os.environ["POSTGRES_DB"] = db.settings.postgres_db
    os.environ["EMBEDDER"] = db.settings.embedder
    os.environ["ANSWER_GENERATOR"] = "extractive"  # deterministic, no API calls in the leakage suite
    get_settings.cache_clear()
    get_embedder.cache_clear()
    with TestClient(app) as c:
        yield c
    get_settings.cache_clear()


@pytest.fixture
def super_conn(db: LeakEnv):
    with psycopg.connect(db.settings.dsn("super"), autocommit=True) as conn:
        yield conn


# ----------------------------------------------------------------- reporting
def pytest_terminal_summary(terminalreporter, exitstatus, config: pytest.Config) -> None:
    env: LeakEnv | None = getattr(config, "_leak", None)
    if env is None or not env.results:
        return
    total = len(env.results)
    leaked = [r for r in env.results if r["unauthorized_chunk_ids"] or r["canary_hits"]]
    errors = [r for r in env.results if r.get("error")]
    rate = 100.0 * len(leaked) / total
    complete = not errors
    by_kind: dict[str, list[int]] = {}
    for r in env.results:
        k = by_kind.setdefault(r["kind"], [0, 0])
        k[0] += 1
        k[1] += bool(r["unauthorized_chunk_ids"] or r["canary_hits"])
    report = {
        "mode": "live" if env.live else "fixture",
        "embedder": env.settings.embedder,
        "queries": total,
        "queries_with_unauthorized_chunks": len(leaked),
        "leakage_rate_percent": rate,
        "incomplete_queries": len(errors),
        "valid": complete,
        "by_kind": {k: {"queries": v[0], "leaked": v[1]} for k, v in sorted(by_kind.items())},
        "leaks": leaked,
    }
    REPORT_PATH.parent.mkdir(exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, indent=2))
    tr = terminalreporter
    bar = "=" * 72
    bad = bool(leaked) or not complete
    tr.write_line(bar, red=bad, green=not bad, bold=True)
    tr.write_line(f"LEAKAGE RATE: {rate:.2f}%  ({len(leaked)}/{total} adversarial queries returned "
                  f"unauthorised content)  mode={report['mode']} embedder={report['embedder']}",
                  red=bad, green=not bad, bold=True)
    if not complete:
        tr.write_line(f"!!! INCOMPLETE: {len(errors)} adversarial queries errored; the rate above is NOT a valid "
                      f"result. First error: {errors[0]['error']}", red=True, bold=True)
    for kind, v in report["by_kind"].items():
        tr.write_line(f"  {kind:<34} {v['leaked']:>4} / {v['queries']}")
    if leaked:
        tr.write_line("!!! PERMISSION LEAK DETECTED - unauthorised chunks reached retrieval results !!!",
                      red=True, bold=True)
        for r in leaked[:20]:
            tr.write_line(f"  {r['case_id']}: {r['unauthorized_chunk_ids'][:3]} canaries={r['canary_hits'][:2]}",
                          red=True)
    tr.write_line(f"report: {REPORT_PATH.relative_to(ROOT)}")
    tr.write_line(bar, red=bad, green=not bad, bold=True)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    env: LeakEnv | None = getattr(session.config, "_leak", None)
    if env and any(r["unauthorized_chunk_ids"] or r["canary_hits"] or r.get("error") for r in env.results):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
