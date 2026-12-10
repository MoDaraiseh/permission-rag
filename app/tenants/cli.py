"""Tenant data generator.

    python -m app.tenants.cli generate                    # CUAD split + synthetic docs
    python -m app.tenants.cli generate --provider claude  # force the Claude API generator
    python -m app.tenants.cli generate --skip-cuad        # synthetic docs only (offline), keeps contracts
    python -m app.tenants.cli generate --regenerate       # rewrite synthetic docs that already exist
    python -m app.tenants.cli seed-users                  # one user per tenant x role

`--provider auto` (default) uses Claude when ANTHROPIC_API_KEY is set, else the template.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
from pathlib import Path

import psycopg
import yaml

from app.config import ROOT, get_settings
from app.permissions import load_matrix
from app.tenants import cuad
from app.tenants.synthetic import (
    DOC_SPECS,
    ClaudeGenerator,
    Generator,
    TemplateGenerator,
    Tenant,
    canary_for,
    render_document,
)

SECRETS_FILE = ROOT / ".secrets" / "dev_api_keys.json"


def load_tenants() -> tuple[list[Tenant], dict]:
    raw = yaml.safe_load(get_settings().tenants_file.read_text())
    tenants = [Tenant(t["tenant_id"], t["name"], t["industry"], t["city"], int(t["headcount"]))
               for t in raw["tenants"]]
    return tenants, raw["cuad"]


def pick_generator(provider: str) -> Generator:
    if provider == "template" or (provider == "auto" and not os.environ.get("ANTHROPIC_API_KEY")):
        return TemplateGenerator()
    return ClaudeGenerator(get_settings().claude_model)


_GENERATOR_RE = re.compile(r"\| Generator: (?P<gen>[^|]+?) \|")


def generate_synthetic(tenant: Tenant, tenant_dir: Path, gen: Generator, seed: int,
                       regenerate: bool) -> list[dict]:
    """Write the three internal docs. Existing files are kept unless `regenerate`
    (so re-running never re-bills the Claude API by accident)."""
    out_dir = tenant_dir / "internal"
    out_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for doc_type, spec in DOC_SPECS.items():
        canary = canary_for(tenant.tenant_id, doc_type, seed)
        path = out_dir / f"{doc_type}.md"
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        if existing and not regenerate and canary in existing:
            m = _GENERATOR_RE.search(existing)
            gen_name = m.group("gen").strip() if m else "unknown"
            print(f"  {tenant.tenant_id}/{doc_type}: kept existing ({gen_name})")
        else:
            body = gen.generate(tenant, doc_type, seed)
            path.write_text(render_document(tenant, doc_type, body, canary, gen.name), encoding="utf-8")
            gen_name = gen.name
            print(f"  {tenant.tenant_id}/{doc_type}: {gen_name}")
        entries.append({
            "file": f"internal/{path.name}",
            "doc_type": doc_type,
            "title": f"{spec['title']} - {tenant.name}",
            "source": f"synthetic://{tenant.tenant_id}/{doc_type}",
            "synthetic": True,
            "metadata": {"generator": gen_name, "canary": canary},
        })
    return entries


def _existing_contracts(tenant_dir: Path) -> list[dict]:
    manifest = tenant_dir / "manifest.json"
    if not manifest.exists():
        return []
    return [d for d in json.loads(manifest.read_text())["documents"] if d["doc_type"] == "contract"]


def cmd_generate(args: argparse.Namespace) -> None:
    s = get_settings()
    tenants, cuad_cfg = load_tenants()
    base = s.data_dir / "raw" / "tenants"
    gen = pick_generator(args.provider)
    seed = int(cuad_cfg["seed"])

    assignment: dict[str, list[str]] = {}
    if not args.skip_cuad:
        per = args.per_tenant or int(cuad_cfg["contracts_per_tenant"])
        contracts = cuad.list_contracts()
        assignment = cuad.assign(contracts, [t.tenant_id for t in tenants], per, seed)
        print(f"CUAD: {len(contracts)} contracts listed, {per} per tenant")

    for t in tenants:
        tdir = base / t.tenant_id
        tdir.mkdir(parents=True, exist_ok=True)
        if assignment:
            docs = cuad.fetch_for_tenant(tdir, assignment[t.tenant_id], s.data_dir / "cache" / "hf")
        else:
            docs = _existing_contracts(tdir)  # --skip-cuad keeps contracts from the previous run
        docs += generate_synthetic(t, tdir, gen, seed, args.regenerate)
        (tdir / "manifest.json").write_text(json.dumps({"tenant_id": t.tenant_id, "documents": docs}, indent=2))
        print(f"{t.tenant_id}: {len(docs)} documents -> {tdir / 'manifest.json'}")


def cmd_seed_users(args: argparse.Namespace) -> None:
    s = get_settings()
    tenants, _ = load_tenants()
    matrix = load_matrix(s.permissions_file)
    keys: dict[str, dict] = {}
    with psycopg.connect(s.dsn("ingest", db=args.db)) as conn, conn.cursor() as cur:
        for t in tenants:
            for role in matrix.roles:
                user_id = f"{t.tenant_id}.{role}"
                api_key = "rk_" + secrets.token_urlsafe(32)
                cur.execute(
                    "INSERT INTO users (user_id, tenant_id, role, api_key_sha256, display_name) "
                    "VALUES (%s, %s, %s, encode(sha256(convert_to(%s, 'UTF8')), 'hex'), %s) "
                    "ON CONFLICT (user_id) DO UPDATE SET api_key_sha256 = EXCLUDED.api_key_sha256, "
                    "tenant_id = EXCLUDED.tenant_id, role = EXCLUDED.role",
                    (user_id, t.tenant_id, role, api_key, f"{role} @ {t.name}"),
                )
                keys[user_id] = {"tenant_id": t.tenant_id, "role": role, "api_key": api_key}
    SECRETS_FILE.parent.mkdir(exist_ok=True)
    SECRETS_FILE.write_text(json.dumps(keys, indent=2))
    os.chmod(SECRETS_FILE, 0o600)
    print(f"seeded {len(keys)} users; dev API keys written to {SECRETS_FILE} (gitignored)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--provider", choices=["auto", "claude", "template"], default="auto")
    g.add_argument("--skip-cuad", action="store_true")
    g.add_argument("--per-tenant", type=int, default=None)
    g.add_argument("--regenerate", action="store_true", help="rewrite synthetic docs even if they already exist")
    u = sub.add_parser("seed-users")
    u.add_argument("--db", default=None)
    args = ap.parse_args()
    {"generate": cmd_generate, "seed-users": cmd_seed_users}[args.cmd](args)


if __name__ == "__main__":
    main()
