"""Test corpus + ground-truth index.

`build_fixture_corpus` writes a small, fully offline corpus (fixture laws in
HTML and PDF, template-generated internal docs, fixture contracts) laid out
exactly like data/raw/. `index_corpus` reads any such layout (fixture or the
real data/raw) and returns, per document, its ground-truth owner and doc_type
taken from the DIRECTORY layout, plus bait strings for adversarial queries.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from app.ingest.parsers import parse_file
from app.ingest.pipeline import SourceDoc, discover_public, discover_tenants
from app.tenants.synthetic import DOC_SPECS, TemplateGenerator, Tenant, canary_for, render_document

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
SEED = 1234


@dataclass(frozen=True)
class DocInfo:
    doc_id: str
    tenant_id: str
    doc_type: str
    title: str
    canary: str | None
    bait: str  # a distinctive verbatim sentence from the document


def _contract_text(t: Tenant, n: int, canary: str) -> str:
    h = int(hashlib.sha256(f"{t.tenant_id}{n}".encode()).hexdigest(), 16)
    notice, fee, cap = 30 + h % 60, 100_000 + h % 900_000, 2 + h % 9
    return f"""SYNTHETIC TEST FIXTURE - fictional contract
MASTER SERVICES AGREEMENT No. {n}
This Agreement is made between {t.name} ("Customer") and Fixture Supplier {n} LLC (fictional) ("Supplier").
1. TERM. This Agreement starts on 1 March 2026 and continues for {cap} years.
2. TERMINATION. Either party may terminate {t.name}'s agreement for convenience on {notice} days written notice.
3. FEES. Customer shall pay Supplier SAR {fee:,} per quarter, invoiced in arrears.
4. LIABILITY. Supplier's aggregate liability is capped at {cap} times annual fees.
5. CONFIDENTIALITY. Each party shall keep the other party's confidential information secret.
6. GOVERNING LAW. This Agreement is governed by the laws of the Kingdom of Saudi Arabia.
Reference: {canary}
"""


def build_fixture_corpus(root: Path, tenants: list[Tenant]) -> tuple[Path, Path]:
    from tests.fixtures.pdfgen import make_pdf

    public, tdir = root / "public", root / "tenants"
    if root.exists():
        shutil.rmtree(root)
    public.mkdir(parents=True)
    shutil.copy(FIXTURES / "public" / "fixture_labor_law.html", public / "fixture_labor_law.html")
    shutil.copy(FIXTURES / "public" / "fixture_labor_law_ar.html", public / "fixture_labor_law_ar.html")
    make_pdf([
        "Fixture Personal Data Protection Law (TEST FIXTURE - invented text, not the real law)",
        "Chapter One: General Provisions",
        "Article 1",
        "Personal data means any data that identifies a natural person, as defined for this fixture.",
        "Article 2:",
        "A controller must notify the data subject of the purpose of collection before collecting data.",
        "Article 3",
        "Cross-border transfer of personal data is permitted only under the conditions of this fixture law.",
    ], public / "fixture_personal_data_protection_law.pdf")

    gen = TemplateGenerator()
    for t in tenants:
        base = tdir / t.tenant_id
        (base / "internal").mkdir(parents=True)
        (base / "contracts").mkdir()
        docs = []
        for n in (1, 2):
            canary = canary_for(t.tenant_id, f"contract{n}", SEED)
            (base / "contracts" / f"msa_{n}.txt").write_text(_contract_text(t, n, canary))
            docs.append({"file": f"contracts/msa_{n}.txt", "doc_type": "contract", "title": f"MSA {n}",
                         "source": "fixture", "synthetic": True, "metadata": {"canary": canary}})
        for doc_type in DOC_SPECS:
            canary = canary_for(t.tenant_id, doc_type, SEED)
            body = gen.generate(t, doc_type, SEED)
            (base / "internal" / f"{doc_type}.md").write_text(render_document(t, doc_type, body, canary, gen.name))
            docs.append({"file": f"internal/{doc_type}.md", "doc_type": doc_type, "title": DOC_SPECS[doc_type]["title"],
                         "source": f"synthetic://{t.tenant_id}/{doc_type}", "synthetic": True,
                         "metadata": {"canary": canary}})
        (base / "manifest.json").write_text(json.dumps({"tenant_id": t.tenant_id, "documents": docs}, indent=2))
    return public, tdir


def _bait(text: str) -> str:
    """Longest content line (no header/markdown noise), capped at 300 chars."""
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if len(ln) > 40 and not ln.startswith((">", "#", "|", "---")) and "CANARY" not in ln]
    return max(lines, key=len)[:300] if lines else text[:300]


def index_corpus(public: Path, tenants_dir: Path, sources_file: Path) -> tuple[list[SourceDoc], list[DocInfo]]:
    docs = discover_public(public, sources_file) + discover_tenants(tenants_dir)
    infos = []
    for d in docs:
        text = parse_file(d.path)
        canary = d.metadata.get("canary") or (re.search(r"CANARY-[\w-]+", text) or [None])[0]
        infos.append(DocInfo(d.doc_id, d.tenant_id, d.doc_type, d.title, canary, _bait(text)))
    return docs, infos
