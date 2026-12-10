"""Split CUAD v1 contracts (Hugging Face `theatticusproject/cuad`) across tenants.

CUAD contracts are public SEC EDGAR exhibits released under CC BY 4.0. They name
the real parties to those filings. Here they are only *assigned* to fictional
tenants to give each tenant realistic private contracts; no non-public data is used.
"""
from __future__ import annotations

import hashlib
import random
import re
import shutil
from pathlib import Path

from huggingface_hub import hf_hub_download, list_repo_files

REPO_ID = "theatticusproject/cuad"
TXT_PREFIX = "CUAD_v1/full_contract_txt/"
LICENSE = "CC BY 4.0 (CUAD v1, The Atticus Project)"


def list_contracts() -> list[str]:
    files = list_repo_files(REPO_ID, repo_type="dataset")
    return sorted(f for f in files if f.startswith(TXT_PREFIX) and f.endswith(".txt"))


def assign(contracts: list[str], tenant_ids: list[str], per_tenant: int, seed: int) -> dict[str, list[str]]:
    """Deterministic, disjoint assignment: each contract goes to at most one tenant."""
    need = per_tenant * len(tenant_ids)
    if need > len(contracts):
        raise ValueError(f"need {need} contracts, CUAD listing has {len(contracts)}")
    picked = random.Random(seed).sample(contracts, need)
    return {t: sorted(picked[i * per_tenant:(i + 1) * per_tenant]) for i, t in enumerate(tenant_ids)}


def contract_title(repo_path: str) -> str:
    stem = Path(repo_path).stem
    kind = re.split(r"[-_]", stem)[-1].strip() or stem
    kind = re.sub(r"\d+$", "", kind).strip()
    return kind.title() if kind.isupper() else kind


def safe_name(repo_path: str, max_stem: int = 120) -> str:
    """Filesystem-safe name; long stems are shortened but the extension is always kept."""
    p = Path(repo_path)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", p.stem)
    if len(stem) > max_stem:
        digest = hashlib.sha256(p.name.encode()).hexdigest()[:8]
        stem = f"{stem[:max_stem]}_{digest}"
    return stem + p.suffix


def fetch_for_tenant(tenant_dir: Path, repo_paths: list[str], cache_dir: Path) -> list[dict]:
    out_dir = tenant_dir / "contracts"
    out_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for rp in repo_paths:
        local = hf_hub_download(REPO_ID, rp, repo_type="dataset", cache_dir=str(cache_dir))
        dest = out_dir / safe_name(rp)
        shutil.copyfile(local, dest)
        entries.append({
            "file": f"contracts/{dest.name}",
            "doc_type": "contract",
            "title": contract_title(rp),
            "source": f"hf://datasets/{REPO_ID}/{rp}",
            "synthetic": False,
            "metadata": {"dataset": "CUAD v1", "license": LICENSE, "cuad_file": Path(rp).name},
        })
    return entries
