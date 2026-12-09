"""Ingestion CLI (runs as rag_ingest).

    python -m app.ingest.cli public                # data/raw/public -> laws
    python -m app.ingest.cli tenants               # data/raw/tenants/*/manifest.json
    python -m app.ingest.cli all
    python -m app.ingest.cli reapply-permissions   # after editing permissions.yaml
    python -m app.ingest.cli stats
"""
from __future__ import annotations

import argparse

import psycopg

from app.config import get_settings
from app.ingest.embedders import get_embedder
from app.ingest.pipeline import discover_public, discover_tenants, ingest, reapply_permissions
from app.permissions import load_matrix


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["public", "tenants", "all", "reapply-permissions", "stats"])
    ap.add_argument("--embedder", default=None, help="bge-m3 | hash (default: $EMBEDDER)")
    ap.add_argument("--db", default=None)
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
        if args.command in {"public", "all"}:
            found = discover_public(s.data_dir / "raw" / "public", s.public_sources_file)
            if not found:
                print("no files in data/raw/public/ (download the BOE laws there first)")
            docs += found
        if args.command in {"tenants", "all"}:
            found = discover_tenants(s.data_dir / "raw" / "tenants")
            if not found:
                print("no tenant manifests (run: python -m app.tenants.cli generate)")
            docs += found
        if not docs:
            return
        embedder = get_embedder(args.embedder or s.embedder)
        print(f"ingesting {len(docs)} documents with {embedder.name}")
        stats = ingest(conn, docs, embedder, matrix)
        print(f"done: {stats}")


if __name__ == "__main__":
    main()
