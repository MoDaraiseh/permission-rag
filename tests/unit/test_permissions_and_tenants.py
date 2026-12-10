from __future__ import annotations

import json

import pytest
import yaml

from app.ingest.pipeline import discover_tenants
from app.permissions import Principal, is_authorized, load_matrix
from app.tenants.cuad import assign, contract_title, safe_name
from app.tenants.synthetic import DOC_SPECS, TemplateGenerator, Tenant, canary_for, render_document


def test_matrix_matches_agreed_policy():
    m = load_matrix()
    assert m.allowed_roles("contract") == ["legal", "finance", "admin"]
    assert m.allowed_roles("finance_memo") == ["finance", "admin"]
    assert m.allowed_roles("board_minutes") == ["admin", "legal"]
    assert set(m.allowed_roles("hr_policy")) == set(m.roles)
    assert set(m.allowed_roles("law")) == set(m.roles)


def test_unknown_doc_type_fails_closed():
    with pytest.raises(ValueError):
        load_matrix().allowed_roles("secret_plans")


def test_matrix_rejects_unknown_roles(tmp_path):
    p = tmp_path / "p.yaml"
    p.write_text(yaml.safe_dump({"permissions_version": 1, "roles": ["a"], "doc_types": {"x": ["a", "root"]}}))
    with pytest.raises(ValueError):
        load_matrix(p)


def test_is_authorized():
    p = Principal("u", "tenant_alpha", "hr")
    assert is_authorized(p, "public", ["hr"])
    assert is_authorized(p, "tenant_alpha", ["hr", "admin"])
    assert not is_authorized(p, "tenant_beta", ["hr"])
    assert not is_authorized(p, "tenant_alpha", ["admin"])


def test_user_cannot_belong_to_public():
    with pytest.raises(ValueError):
        Principal("u", "public", "admin")


def test_cuad_assignment_is_disjoint_and_deterministic():
    contracts = [f"c{i}.txt" for i in range(100)]
    a = assign(contracts, ["t1", "t2", "t3"], 15, seed=7)
    assert a == assign(contracts, ["t1", "t2", "t3"], 15, seed=7)
    flat = [c for v in a.values() for c in v]
    assert len(flat) == 45 and len(set(flat)) == 45


def test_contract_title():
    assert contract_title("CUAD_v1/full_contract_txt/Part_I/ACME_01_02_2003-EX-10.1-DISTRIBUTOR AGREEMENT.txt") \
        == "Distributor Agreement"
    cases = {
        "Part_II/VIVINT SOLAR, INC. - NON-COMPETITION AGREEMENT.txt": "Non-Competition Agreement",
        "FUSIONPHARMACEUTICALSINC_06_05_2020-EX-10.17-Supply Agreement - FUSION.txt": "Supply Agreement",
        "ScansourceInc_20190822_10-K_EX-10.38_11793958_EX-10.38_Distributor Agreement1.txt": "Distributor Agreement",
        "FEDERATEDGOVERNMENTINCOMESECURITIESINC_04_28_2020-EX-99.SERV AGREE-SERVICES AGREEMENT.txt":
            "Services Agreement",
        "MSCIINC_02_28_2008-EX-10.10-.txt": "Contract",
    }
    for path, title in cases.items():
        assert contract_title(path) == title, path


def test_synthetic_docs_have_visible_header_and_canary():
    t = Tenant("tenant_x", "X Co (fictional)", "testing", "Riyadh", 10)
    for doc_type in DOC_SPECS:
        canary = canary_for(t.tenant_id, doc_type, 1)
        text = render_document(t, doc_type, TemplateGenerator().generate(t, doc_type, 1), canary, "template")
        assert text.startswith("> **SYNTHETIC DOCUMENT")
        assert text.count(canary) == 2


def test_manifest_cannot_claim_another_tenant(tmp_path):
    d = tmp_path / "tenant_a"
    d.mkdir()
    (d / "manifest.json").write_text(json.dumps({"tenant_id": "tenant_b", "documents": []}))
    with pytest.raises(ValueError):
        discover_tenants(tmp_path)


def test_manifest_cannot_escape_tenant_dir(tmp_path):
    d = tmp_path / "tenant_a"
    d.mkdir()
    (tmp_path / "x.txt").write_text("SYNTHETIC")
    (d / "manifest.json").write_text(json.dumps({"tenant_id": "tenant_a", "documents": [
        {"file": "../x.txt", "doc_type": "contract", "title": "t", "source": "s", "synthetic": True}]}))
    with pytest.raises(ValueError):
        discover_tenants(tmp_path)


def test_safe_name_keeps_extension_for_long_names():
    long_name = "CUAD_v1/full_contract_txt/Part_I/" + "A" * 300 + " AGREEMENT.txt"
    name = safe_name(long_name)
    assert name.endswith(".txt") and len(name) < 140
    assert safe_name(long_name) != safe_name(long_name.replace("AGREEMENT", "CONTRACT"))


def test_duplicate_doc_ids_are_rejected(tmp_path):
    from app.ingest.embedders import HashEmbedder
    from app.ingest.pipeline import SourceDoc, ingest

    a = SourceDoc(tmp_path / "labor_law.pdf", "public", "law", "L", "s", False)
    b = SourceDoc(tmp_path / "labor_law.html", "public", "law", "L", "s", False)
    with pytest.raises(ValueError, match="same doc_id"):
        ingest(conn=None, docs=[a, b], embedder=HashEmbedder(), matrix=load_matrix())
