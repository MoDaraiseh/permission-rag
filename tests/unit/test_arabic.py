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
