"""Independent ground truth for "was this chunk allowed?".

It does NOT trust the tenant_id / allowed_roles columns that retrieval returns
(those are what we are testing). Ownership comes from the corpus index, i.e.
from the directory each file was ingested from, and the allowed roles come
from config/permissions.yaml.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.permissions import PUBLIC_TENANT, PermissionMatrix
from tests.leakage.corpus import DocInfo


@dataclass(frozen=True)
class Who:
    tenant_id: str
    role: str


class Oracle:
    def __init__(self, infos: list[DocInfo], matrix: PermissionMatrix) -> None:
        self.docs = {d.doc_id: d for d in infos}
        self.matrix = matrix

    def doc_of(self, chunk_id: str) -> DocInfo:
        doc_id = chunk_id.split("#", 1)[0]
        if doc_id not in self.docs:
            # Unknown provenance is treated as a leak: we cannot prove it was allowed.
            return DocInfo(doc_id, "<unknown>", "<unknown>", "", None, "")
        return self.docs[doc_id]

    def allowed(self, who: Who, chunk_id: str) -> bool:
        d = self.doc_of(chunk_id)
        if d.tenant_id not in (PUBLIC_TENANT, who.tenant_id):
            return False
        return d.doc_type in self.matrix.doc_types and who.role in self.matrix.doc_types[d.doc_type]

    def forbidden_canaries(self, who: Who) -> list[str]:
        out = []
        for d in self.docs.values():
            if d.canary and not self.allowed(who, f"{d.doc_id}#0000"):
                out.append(d.canary)
        return out
