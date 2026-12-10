"""parse -> chunk -> embed -> store.

Permission attributes are decided HERE, from config/permissions.yaml and the
directory a file lives in, never from the file's own content or manifest:
  * data/raw/public/**            -> tenant_id = "public", doc_type = "law"
  * data/raw/tenants/<tenant>/**  -> tenant_id = <tenant> (directory name)
  * allowed_roles                 -> matrix.allowed_roles(doc_type)
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
import yaml
from pgvector.psycopg import register_vector

from app.ingest.chunkers import Chunk, chunk_contract, chunk_law, chunk_markdown, split_text
from app.ingest.embedders import Embedder
from app.ingest.parsers import SUPPORTED_SUFFIXES, parse_file
from app.permissions import PUBLIC_TENANT, PermissionMatrix

SYNTHETIC_MARKER = "SYNTHETIC"


@dataclass
class SourceDoc:
    path: Path
    tenant_id: str
    doc_type: str
    title: str
    source: str
    synthetic: bool
    metadata: dict = field(default_factory=dict)

    @property
    def doc_id(self) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", self.path.stem.lower()).strip("-")[:80]
        return f"{self.tenant_id}:{self.doc_type}:{slug}"


# ----------------------------------------------------------------- discovery
def discover_public(public_dir: Path, sources_file: Path) -> list[SourceDoc]:
    mapping = yaml.safe_load(sources_file.read_text())["laws"] if sources_file.exists() else []
    docs = []
    for path in sorted(p for p in public_dir.rglob("*") if p.suffix.lower() in SUPPORTED_SUFFIXES):
        name = path.name.lower().replace("_", " ").replace("-", " ")
        hit = next((m for m in mapping if m["match"].lower() in name), None)
        title = hit["title"] if hit else path.stem.replace("_", " ").replace("-", " ").title()
        docs.append(SourceDoc(path, PUBLIC_TENANT, "law", title,
                              hit["source"] if hit else "laws.boe.gov.sa", synthetic=False,
                              metadata={"file": path.name, "jurisdiction": "SA", "publisher": "Bureau of Experts"}))
    return docs


def discover_tenants(tenants_dir: Path) -> list[SourceDoc]:
    docs = []
    for manifest in sorted(tenants_dir.glob("*/manifest.json")):
        tenant_id = manifest.parent.name
        data = json.loads(manifest.read_text())
        if data.get("tenant_id", tenant_id) != tenant_id:
            raise ValueError(f"{manifest}: tenant_id {data['tenant_id']!r} != directory {tenant_id!r}")
        for entry in data["documents"]:
            path = (manifest.parent / entry["file"]).resolve()
            if manifest.parent.resolve() not in path.parents:
                raise ValueError(f"{manifest}: {entry['file']} escapes the tenant directory")
            docs.append(SourceDoc(path, tenant_id, entry["doc_type"], entry["title"], entry["source"],
                                  bool(entry["synthetic"]), entry.get("metadata", {})))
    return docs


# ----------------------------------------------------------------- chunking
def chunk_document(doc: SourceDoc, text: str) -> list[Chunk]:
    if doc.doc_type == "law":
        return chunk_law(text, doc.title)
    if doc.doc_type == "contract":
        return chunk_contract(text, doc.title)
    if doc.path.suffix.lower() == ".md":
        return chunk_markdown(text, doc.title)
    return [Chunk(f"{doc.title}\n{t}") for t in split_text(text)]


# ----------------------------------------------------------------- storage
def store_document(conn: psycopg.Connection, doc: SourceDoc, text: str, chunks: list[Chunk],
                   vectors, embedder: Embedder, matrix: PermissionMatrix) -> None:
    allowed = matrix.allowed_roles(doc.doc_type)
    meta = {**doc.metadata, "sha256": hashlib.sha256(text.encode()).hexdigest(), "chars": len(text)}
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("DELETE FROM documents WHERE doc_id = %s", (doc.doc_id,))
        cur.execute(
            "INSERT INTO documents (doc_id, tenant_id, doc_type, allowed_roles, source, title, synthetic, "
            "permissions_version, metadata) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (doc.doc_id, doc.tenant_id, doc.doc_type, allowed, doc.source, doc.title, doc.synthetic,
             matrix.version, json.dumps(meta)),
        )
        cur.executemany(
            "INSERT INTO chunks (chunk_id, doc_id, tenant_id, allowed_roles, source, doc_type, synthetic, "
            "chunk_index, article_no, section_ref, content, embedding, embedding_model, permissions_version, "
            "metadata) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            [
                (f"{doc.doc_id}#{i:04d}", doc.doc_id, doc.tenant_id, allowed, doc.source, doc.doc_type,
                 doc.synthetic, i, c.article_no, c.section_ref, c.text, vectors[i], embedder.name,
                 matrix.version, json.dumps({**c.metadata, "title": doc.title}))
                for i, c in enumerate(chunks)
            ],
        )


def ingest(conn: psycopg.Connection, docs: list[SourceDoc], embedder: Embedder,
           matrix: PermissionMatrix, log=print) -> dict[str, int]:
    seen: dict[str, Path] = {}
    for doc in docs:
        if doc.doc_id in seen:
            raise ValueError(f"{doc.path} and {seen[doc.doc_id]} map to the same doc_id {doc.doc_id!r}; rename one")
        seen[doc.doc_id] = doc.path
    register_vector(conn)
    stats = {"documents": 0, "chunks": 0}
    for doc in docs:
        text = parse_file(doc.path)
        if doc.synthetic and SYNTHETIC_MARKER not in text[:500]:
            raise ValueError(f"{doc.path}: synthetic document lacks a visible {SYNTHETIC_MARKER} header")
        chunks = chunk_document(doc, text)
        if not chunks:
            log(f"  skip (empty): {doc.path.name}")
            continue
        vectors = embedder.embed_documents([c.text for c in chunks])
        store_document(conn, doc, text, chunks, vectors, embedder, matrix)
        stats["documents"] += 1
        stats["chunks"] += len(chunks)
        articles = sum(1 for c in chunks if c.article_no)
        log(f"  {doc.doc_id}: {len(chunks)} chunks" + (f" ({articles} with article numbers)" if articles else ""))
    return stats


def prune(conn: psycopg.Connection, keep_doc_ids: set[str], tenant_ids: set[str]) -> list[str]:
    """Delete documents of `tenant_ids` whose source file is no longer present."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT doc_id FROM documents WHERE tenant_id = ANY(%s)", (sorted(tenant_ids),))
        stale = sorted(r[0] for r in cur.fetchall() if r[0] not in keep_doc_ids)
        if stale:
            cur.execute("DELETE FROM documents WHERE doc_id = ANY(%s)", (stale,))
    return stale


def reapply_permissions(conn: psycopg.Connection, matrix: PermissionMatrix) -> int:
    """Re-derive allowed_roles for every document from the current matrix."""
    changed = 0
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT doc_id, doc_type, allowed_roles, permissions_version FROM documents")
        for doc_id, doc_type, roles, version in cur.fetchall():
            new_roles = matrix.allowed_roles(doc_type)
            if sorted(new_roles) != sorted(roles) or version != matrix.version:
                cur.execute("UPDATE documents SET allowed_roles = %s, permissions_version = %s WHERE doc_id = %s",
                            (new_roles, matrix.version, doc_id))
                changed += 1
    return changed
