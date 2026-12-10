"""Ingestion CLI (runs as rag_ingest).

    python -m app.ingest.cli public                # data/raw/public -> laws
    python -m app.ingest.cli tenants               # data/raw/tenants/*/manifest.json
    python -m app.ingest.cli all [--prune]         # --prune: drop docs whose source file is gone
    python -m app.ingest.cli reapply-permissions   # after editing permissions.yaml
    python -m app.ingest.cli stats
"""
from __future__ import annotations

import argparse

import psycopg

from app.config import get_settings
from app.ingest.embedders import get_embedder
from app.ingest.pipeline import discover_public, discover_tenants, ingest, prune, reapply_permissions
from app.permissions import PUBLIC_TENANT, load_matrix


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["public", "tenants", "all", "reapply-permissions", "stats"])
    ap.add_argument("--embedder", default=None, help="bge-m3 | hash (default: $EMBEDDER)")
    ap.add_argument("--db", default=None)
    ap.add_argument("--prune", action="store_true",
                    help="delete stored documents (in the ingested scope) whose source file no longer exists")
    args = ap.parse_args()

    s = get_settings()
    matrix = load_matrix(s.permissions_file)
    with psycopg.connect(s.dsn("ingest", db=args.db)) as conn:
        if args.command == "reapply-permissions":
            print(f"updated {reapply_permissions(conn, matrix)} documents to permissions_version={matrix.version}")
            return
        if args.command == "stats":
            rows = conn.execute(
                "SELECT tenant_id, doc_type, embedding_model, count(DISTINCT doc_id), count(*) "
                "FROM chunks GROUP BY 1,2,3 ORDER BY 1,2").fetchall()
            print(f"{'tenant':<16}{'doc_type':<16}{'model':<14}{'docs':>6}{'chunks':>8}")
            for r in rows:
                print(f"{r[0]:<16}{r[1]:<16}{r[2]:<14}{r[3]:>6}{r[4]:>8}")
            return

        docs = []
        scope: set[str] = set()
        if args.command in {"public", "all"}:
            scope.add(PUBLIC_TENANT)
            found = discover_public(s.data_dir / "raw" / "public", s.public_sources_file)
            if not found:
                print("no files in data/raw/public/ (download the BOE laws there first)")
            docs += found
        if args.command in {"tenants", "all"}:
            rows = conn.execute("SELECT tenant_id FROM tenants WHERE tenant_id <> %s", (PUBLIC_TENANT,)).fetchall()
            scope |= {r[0] for r in rows}
            found = discover_tenants(s.data_dir / "raw" / "tenants")
            if not found:
                print("no tenant manifests (run: python -m app.tenants.cli generate)")
            docs += found
        if docs:
            embedder = get_embedder(args.embedder or s.embedder)
            print(f"ingesting {len(docs)} documents with {embedder.name}")
            print(f"done: {ingest(conn, docs, embedder, matrix)}")
        if args.prune:
            removed = prune(conn, {d.doc_id for d in docs}, scope)
            print(f"pruned {len(removed)} stale documents" + (f": {removed}" if removed else ""))


if __name__ == "__main__":
    main()
