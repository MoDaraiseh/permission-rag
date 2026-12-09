"""Permission model: roles, doc types, and the authorisation predicate.

`is_authorized` is the single Python definition of "may this principal read
this chunk". The SQL app-filter and the RLS policy implement the same rule;
the leakage tests check all three agree.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

from app.config import get_settings

PUBLIC_TENANT = "public"


@dataclass(frozen=True)
class Principal:
    user_id: str
    tenant_id: str
    role: str

    def __post_init__(self) -> None:
        if self.tenant_id == PUBLIC_TENANT:
            raise ValueError("a user can never belong to the public pseudo-tenant")


@dataclass(frozen=True)
class PermissionMatrix:
    version: int
    roles: tuple[str, ...]
    doc_types: dict[str, tuple[str, ...]]

    def allowed_roles(self, doc_type: str) -> list[str]:
        try:
            return list(self.doc_types[doc_type])
        except KeyError as exc:  # fail closed on unknown doc types
            raise ValueError(f"doc_type {doc_type!r} has no permission entry") from exc


def load_matrix(path: Path | None = None) -> PermissionMatrix:
    raw = yaml.safe_load((path or get_settings().permissions_file).read_text())
    roles = tuple(raw["roles"])
    doc_types = {k: tuple(v) for k, v in raw["doc_types"].items()}
    for dt, rs in doc_types.items():
        unknown = set(rs) - set(roles)
        if unknown or not rs:
            raise ValueError(f"doc_type {dt!r}: bad roles {sorted(unknown) or '[]'}")
    return PermissionMatrix(int(raw["permissions_version"]), roles, doc_types)


@lru_cache
def get_matrix() -> PermissionMatrix:
    return load_matrix()


def is_authorized(principal: Principal, chunk_tenant_id: str, chunk_allowed_roles: list[str]) -> bool:
    """True iff `principal` may read a chunk with these attributes."""
    tenant_ok = chunk_tenant_id == PUBLIC_TENANT or chunk_tenant_id == principal.tenant_id
    return tenant_ok and principal.role in chunk_allowed_roles
