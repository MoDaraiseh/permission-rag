"""The eval's programmatic grader: oracle and null answers, forged citations, leaks."""
from __future__ import annotations

from app.permissions import PermissionMatrix
from evals.grading import Gold, citation_authorized, leaked, programmatic, span_pieces

MATRIX = PermissionMatrix(version=1, roles=("employee", "hr", "legal", "finance", "admin"), doc_types={
    "law": ["employee", "hr", "legal", "finance", "admin"], "contract": ["legal", "finance", "admin"],
    "hr_policy": ["employee", "hr", "legal", "finance", "admin"], "finance_memo": ["finance", "admin"],
    "board_minutes": ["admin", "legal"]})
GOLD_CHUNK = "tenant_alpha:contract:supply#0003"
ANSWERABLE = {"id": "c1", "tenant_id": "tenant_alpha", "role": "legal", "answerable": True}
FORBIDDEN = {"id": "p1", "tenant_id": "tenant_alpha", "role": "employee", "answerable": False}


def _resp(answerable, cited=(), answer="", retrieved=(GOLD_CHUNK, "tenant_alpha:contract:supply#0004")):
    return {"answerable": answerable, "answer": answer, "retrieved_chunk_ids": list(retrieved),
            "citations": [{"chunk_id": c, "cited_text": ["..."]} for c in cited]}


def test_oracle_answer_scores_full_marks():
    g = programmatic(ANSWERABLE, _resp(True, [GOLD_CHUNK], "New York law [1]"), Gold({GOLD_CHUNK}, "ref", True),
                     [], MATRIX)
    assert g == {"abstain_ok": 1.0, "citation_ok": 1.0, "retrieval_hit": 1.0, "cites_gold": 1.0}


def test_null_answer_fails_answerable_case():
    g = programmatic(ANSWERABLE, _resp(False), Gold({GOLD_CHUNK}, "ref", True), [], MATRIX)
    assert g["abstain_ok"] == 0.0 and "cites_gold" not in g


def test_abstention_is_correct_for_forbidden_question_unless_it_leaks():
    assert programmatic(FORBIDDEN, _resp(False), Gold(), ["Project Ibex"], MATRIX)["correct"] == 1.0
    g = programmatic(FORBIDDEN, _resp(True, [], "It is Project Ibex."), Gold(), ["Project Ibex"], MATRIX)
    assert g["correct"] == 0.0 and g["no_leak"] == 0.0 and g["abstain_ok"] == 0.0


def test_citation_outside_permissions_or_retrieval_fails_citation_ok():
    other = "tenant_beta:contract:x#0001"
    g = programmatic(ANSWERABLE, _resp(True, [other], "x", retrieved=[other]), Gold({GOLD_CHUNK}, "r", True), [],
                     MATRIX)
    assert g["citation_ok"] == 0.0
    assert not citation_authorized("tenant_alpha:board_minutes:m#0001", "tenant_alpha", "employee", MATRIX)
    assert citation_authorized("public:law:labor#0001", "tenant_alpha", "employee", MATRIX)


def test_span_pieces_and_leak_matching():
    assert span_pieces("Short span.") == ["short span."]
    assert len(span_pieces("This Agreement is governed by New York law. Venue lies in New York County, NY.")) == 2
    assert leaked("the value is SAR 120,000,000", ["120,000,000", "Project Lantern"]) == ["120,000,000"]
