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


_KIND_RE = re.compile(r"agreement|contract|license|licence|amendment|addendum|terms|plan|deed|lease", re.I)


def contract_title(repo_path: str) -> str:
    """Readable title from a CUAD filename such as 'ACME_01_02_2003-EX-10.1-Supply Agreement - ACME.txt'."""
    parts = re.split(r" - |_", Path(repo_path).stem)
    parts = [re.sub(r"^.*-EX-[^-]*-", "", p, flags=re.I) for p in parts]  # drop 'COMPANY_DATE-EX-n-'
    kind = next((p for p in reversed(parts) if _KIND_RE.search(p)), "")
    kind = re.sub(r"\d+$", "", kind).strip(" -.")
    if not kind:
        return "Contract"
    return kind.title() if any(w.isupper() and len(w) > 3 for w in kind.split()) else kind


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
