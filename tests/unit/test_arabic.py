"""Arabic law ingestion: ordinal article numbers, headings, cleanup, language and law pairing."""
from __future__ import annotations

from pathlib import Path

import pytest

from app.config import ROOT
from app.ingest.arabic import clean, detect_lang, looks_reversed, match_key, ordinal_to_int
from app.ingest.chunkers import chunk_law
from app.ingest.parsers import normalize_text, parse_file
from app.ingest.pipeline import SourceDoc, chunk_document, discover_public

FIXTURES = ROOT / "tests" / "fixtures" / "public"
SOURCES = ROOT / "config" / "public_sources.yaml"


@pytest.mark.parametrize(("words", "n"), [
    ("الأولى", 1), ("الأول", 1), ("الثانية", 2), ("العاشرة", 10), ("الحادية عشرة", 11),
    ("الثانية عشرة", 12), ("التاسعة عشرة", 19), ("العشرون", 20), ("العشرين", 20),
    ("الحادية والعشرون", 21), ("الخامسة والأربعون", 45), ("المائة", 100), ("المئة", 100),
    ("الحادية بعد المائة", 101), ("الحادية عشرة بعد المائة", 111),
    ("الخامسة والعشرون بعد المائتين", 225), ("الثلاثمائة", 300), ("الأولى بعد الثلاث مائة", 301),
    ("الثانيـــة", 2), ("الثَّانِيَةُ", 2),  # tatweel and diacritics
])
def test_arabic_ordinals(words, n):
    assert ordinal_to_int(words) == n


@pytest.mark.parametrize("words", ["هذا", "بعد", "الثلاث", "النظام", ""])
def test_non_numbers_are_rejected(words):
    assert ordinal_to_int(words) is None


@pytest.mark.parametrize("heading", [
    "المادة السابعة", "المادة السابعة:", "المادة (7)", "المادة (٧):", "المادة ٧", "المادة السابعة - نص",
    "المـادة الســابعة",
])
def test_arabic_heading_variants(heading):
    chunks = chunk_law(clean(f"المادة السادسة\nست.\n{heading}\nنص السابعة."), "ن", lang="ar")
    assert [c.article_no for c in chunks] == ["6", "7"]
    assert chunks[1].text.startswith("ن — المادة 7\n")


def test_arabic_cross_reference_is_not_a_heading():
    text = ("المادة العاشرة\nيستحق الأجر وفقا لما ورد في\nالمادة الخامسة من هذا النظام والعقد.\n"
            "المادة الحادية عشرة\nنهاية.")
    chunks = chunk_law(text, "ن", lang="ar")
    assert [c.article_no for c in chunks] == ["10", "11"]
    assert "المادة الخامسة من هذا النظام" in chunks[0].text


def test_arabic_and_english_fixture_share_law_id_and_article_numbers():
    docs = {d.lang: d for d in discover_public(FIXTURES, SOURCES)}
    en, ar = docs["en"], docs["ar"]
    assert (en.doc_id, ar.doc_id) == ("public:law:labor-law-en", "public:law:labor-law-ar")
    assert en.metadata["law_id"] == ar.metadata["law_id"] == "labor-law"
    assert ar.title == "نظام العمل" and en.title == "Labor Law"
    en_articles = [c.article_no for c in chunk_document(en, parse_file(en.path)) if c.article_no]
    ar_chunks = chunk_document(ar, parse_file(ar.path))
    assert [c.article_no for c in ar_chunks if c.article_no] == en_articles == ["1", "2", "3", "4"]
    by_no = {c.article_no: c for c in ar_chunks}
    assert by_no["2"].metadata["chapter"].startswith("الباب الأول")
    assert "الباب الثاني" not in by_no["2"].text  # chapter heading belongs to the next article
    assert "المادة الثانية من هذا النظام" in by_no["3"].text  # cross-reference stays in place
    text = parse_file(ar.path)
    assert "التاسعة والتسعون" not in text and "السابعة والسبعون" not in text  # <script>, <nav>


def test_cleanup_keeps_letters_and_digits_but_drops_tatweel_and_vowels():
    assert normalize_text("مُدَّةُ التجربـــة ٩٠ يومًا") == "مدة التجربة ٩٠ يوما"
    # Presentation forms (as some PDFs emit them) become plain letters.
    assert normalize_text("ﻟﺎﻣ") == "لام"
    key = match_key("المادة ١٢ أولى")
    assert key == "الماده 12 اولي" and len(key) == len("المادة ١٢ أولى")


def test_language_detection():
    assert detect_lang("ما مدة التجربة في نظام العمل؟") == "ar"
    assert detect_lang("ما القانون الحاكم لعقد Acme Supply Agreement؟") == "ar"
    assert detect_lang("What is the probation period under the Labor Law?") == "en"
    assert detect_lang("12345") == "en"


def test_reversed_pdf_text_is_detected():
    assert looks_reversed("ىلولأا ةداملا\nصن\nةيناثلا ةداملا")
    assert not looks_reversed("المادة الأولى\nنص\nالمادة الثانية")


def test_arabic_only_filename_gets_a_stable_doc_id(tmp_path: Path):
    doc = SourceDoc(tmp_path / "نظام_مجهول.html", "public", "law", "t", "s", False, lang="ar")
    assert doc.doc_id.startswith("public:law:doc-") and doc.doc_id == SourceDoc(
        tmp_path / "نظام_مجهول.html", "public", "law", "t", "s", False).doc_id


# ----------------------------------------------------------------- answering
def _ar_chunk(cid: str, content: str, article_no: str | None = "2"):
    from app.retrieval.retriever import RetrievedChunk

    return RetrievedChunk(cid, cid.split("#")[0], "public", ["employee"], "s", "law", False, article_no, None,
                          content, 0.9, {"title": "نظام العمل"}, permissions_version=1, lang="ar")


def test_arabic_sentences_are_citable_blocks():
    from app.answer.generators import split_blocks

    assert split_blocks("مدة التجربة تسعون يوما؛ ويجوز تمديدها. Then English. ثم عربي؟ نعم") == [
        "مدة التجربة تسعون يوما؛", "ويجوز تمديدها.", "Then English.", "ثم عربي؟", "نعم"]


def test_arabic_citation_title():
    from app.answer.generators import chunk_title

    assert chunk_title(_ar_chunk("public:law:labor-law-ar#0002", "x")) == "نظام العمل، المادة 2"


def test_extractive_answers_arabic_questions_from_arabic_text():
    from app.answer.generators import ExtractiveAnswerer
    from app.answer.service import verify_citations

    chunks = [_ar_chunk("public:law:labor-law-ar#0002",
                        "نظام العمل — المادة 2\nفترة التجربة: يجوز وضع العامل تحت التجربة مدة لا تزيد على تسعين يوما.")]
    d = ExtractiveAnswerer().answer("ما مدة التجربة للعامل؟", chunks)
    assert d.answerable and "تسعين يوما" in d.segments[0].text
    verify_citations(d, chunks)
    assert not ExtractiveAnswerer().answer("ما مدة التجربة للعامل؟", [
        _ar_chunk("public:law:labor-law-en#0002", "Article 2\nProbation may not exceed ninety days.")]).answerable


def test_system_prompt_asks_for_the_question_language_and_arabic_citations():
    from app.answer.generators import SYSTEM_PROMPT

    assert "language of the question" in SYSTEM_PROMPT and "authoritative" in SYSTEM_PROMPT


def test_cache_namespace_includes_the_answer_language():
    from app.answer.generators import ExtractiveAnswerer
    from app.answer.router import Route
    from app.answer.service import AnswerService

    svc = AnswerService(retriever=None, answerer=ExtractiveAnswerer())
    route = Route("m", "simple", "simple", {})
    assert svc._route_key(route, "ar") != svc._route_key(route, "en")


@pytest.mark.parametrize(("question", "rule"), [
    ("ما مدة التجربة في نظام العمل؟", "simple"),
    ("قارن بين حقوق الإنهاء للطرفين.", "reasoning"),
    ("لماذا يجوز للمورد تعليق التسليم؟", "reasoning"),
    ("اشرح شرط الحصرية", "reasoning"),
    ("ما الذي يحدث إذا تأخر العميل في الدفع؟", "reasoning"),
    ("ما مدة العقد؟ وهل يتجدد تلقائيا؟", "multi_part"),
    ("ما مدة العقد وما فترة الإشعار؟", "multi_part"),
])
def test_arabic_routing(question, rule):
    from app.answer.router import RuleRouter

    assert RuleRouter().route(question, [_ar_chunk("public:law:labor-law-ar#0002", "x")]).rule == rule
