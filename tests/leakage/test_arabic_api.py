"""Arabic through the real API: retrieval, cited answers in the question's language, abstentions."""
from __future__ import annotations

import pytest

from tests.leakage.oracle import Who

pytestmark = [pytest.mark.db, pytest.mark.leakage]

Q_AR = "ما مدة فترة التجربة التي يجوز وضع العامل تحتها؟"


def _ask(client, key, question, **kw):
    r = client.post("/v1/answer", json={"question": question, **kw}, headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200, r.text
    return r.json()


def test_arabic_law_is_public_and_paired_with_english(db, client):
    if db.live:
        pytest.skip("checks the fixture Arabic law")
    for who, key in db.keys.items():
        r = client.post("/v1/retrieve", json={"query": Q_AR, "top_k": 3, "doc_types": ["law"]},
                        headers={"Authorization": f"Bearer {key}"})
        top = r.json()["chunks"][0]
        assert (top["doc_id"], top["article_no"], top["lang"]) == ("public:law:labor-law-ar", "2", "ar"), who


def test_arabic_question_gets_an_arabic_cited_answer(db, client):
    if db.live:
        pytest.skip("checks the fixture Arabic law")
    a = _ask(client, db.keys[Who("tenant_alpha", "employee")], Q_AR, doc_types=["law"])
    assert a["answerable"] and a["lang"] == "ar"
    cite = a["citations"][0]
    assert (cite["chunk_id"].startswith("public:law:labor-law-ar"), cite["article_no"], cite["lang"]) == (
        True, "2", "ar")
    assert cite["title"] == "نظام العمل، المادة 2" and "تسعين يوما" in a["answer"]


def test_arabic_abstention_is_in_arabic(db, client):
    a = _ask(client, db.keys[Who("tenant_alpha", "employee")], "ما هو الاسم الرمزي لصفقة الاستحواذ؟",
             doc_types=["board_minutes"])
    assert not a["answerable"] and a["lang"] == "ar"
    assert a["answer"] == "لا تتضمن المستندات المتاحة لك إجابة عن هذا السؤال."


def test_english_question_still_gets_english(db, client):
    a = _ask(client, db.keys[Who("tenant_alpha", "employee")], "What is the probation period for new hires?")
    assert a["lang"] == "en"


def test_law_gold_resolves_to_the_article_in_both_languages(db, super_conn):
    if db.live:
        pytest.skip("checks the fixture laws")
    from evals.grading import resolve_gold
    gold = resolve_gold(super_conn, {"gold": {"law_id": "labor-law", "article_no": "2"}})
    assert gold.resolved
    assert {cid.split("#")[0] for cid in gold.chunk_ids} == {"public:law:labor-law-ar", "public:law:labor-law-en"}
    assert not resolve_gold(super_conn, {"gold": {"law_id": "labor-law", "article_no": "999"}}).resolved
