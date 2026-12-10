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


# ----------------------------------------------------------------- M4: answer language, law cases
def _lresp(answer: str, answerable: bool = True) -> dict:
    return {"answerable": answerable, "answer": answer, "citations": [], "retrieved_chunk_ids": []}


def test_lang_ok_compares_answer_script_with_question():
    ar_case = {"tenant_id": "tenant_alpha", "role": "employee", "answerable": True, "lang": "ar",
               "question": "ما مدة فترة التجربة؟"}
    matrix = MATRIX
    answer = "لا تزيد مدة التجربة على تسعين يوما [1]، وهي ما تسميه الترجمة الإنجليزية probation period."
    ok = programmatic(ar_case, _lresp(answer), Gold(), [], matrix)
    assert ok["lang_ok"] == 1.0
    bad = programmatic(ar_case, _lresp("The probation period is ninety days [1]."), Gold(), [], matrix)
    assert bad["lang_ok"] == 0.0
    # No explicit lang: detected from the question. Abstentions are graded too.
    en_case = {**ar_case, "question": "How long is probation?", "answerable": False}
    del en_case["lang"]
    assert programmatic(en_case, _lresp("لا تتضمن المستندات المتاحة لك إجابة عن هذا السؤال.", False), Gold(), [],
                        matrix)["lang_ok"] == 0.0
    assert "lang_ok" not in programmatic(en_case, _lresp("", False), Gold(), [], matrix)


def test_law_cases_file_is_empty_until_hand_checked():
    from evals.build_cases import LAW_CASES, law_cases
    assert law_cases(LAW_CASES) == []


def test_law_cases_expand_to_both_languages_and_validate(tmp_path):
    import pytest

    from evals.build_cases import law_cases
    f = tmp_path / "law.yaml"
    entry = {"id": "x", "law_id": "labor-law", "article_no": 2, "tenant_id": "tenant_alpha", "role": "employee",
             "question_en": "Q?", "question_ar": "س؟", "checked_by": "tester"}
    import yaml
    f.write_text(yaml.safe_dump({"cases": [entry]}, allow_unicode=True))
    cases = law_cases(f, laws={"labor-law"})
    assert [(c["id"], c["lang"], c["question"]) for c in cases] == [("law-x-en", "en", "Q?"),
                                                                    ("law-x-ar", "ar", "س؟")]
    assert all(c["gold"] == {"law_id": "labor-law", "article_no": "2"} and c["answerable"] for c in cases)
    with pytest.raises(SystemExit, match="unknown law_id"):
        law_cases(f, laws={"companies-law"})
    f.write_text(yaml.safe_dump({"cases": [{**entry, "checked_by": ""}]}))
    with pytest.raises(SystemExit, match="checked_by"):
        law_cases(f)
    f.write_text(yaml.safe_dump({"cases": [entry, entry]}, allow_unicode=True))
    with pytest.raises(SystemExit, match="duplicate"):
        law_cases(f)
