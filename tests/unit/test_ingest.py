"""Parsers, chunkers and embedders (no database needed)."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from app.ingest.chunkers import chunk_contract, chunk_law, chunk_markdown, split_text, words_to_int
from app.ingest.embedders import HashEmbedder
from app.ingest.parsers import parse_file
from tests.fixtures.pdfgen import make_pdf

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def test_html_parser_drops_chrome_and_keeps_articles():
    text = parse_file(FIXTURES / "public" / "fixture_labor_law.html")
    assert "Article 99" not in text and "Article 77" not in text  # <script> and <nav> removed
    assert "Copyright" not in text
    assert "Article (3):" in text and "Article Four" in text


def test_pdf_parser_multi_page(tmp_path):
    lines = ["Fixture Law", "Article 1", "First."] + [f"filler {i}" for i in range(80)] + ["Article 2", "Second."]
    text = parse_file(make_pdf(lines, tmp_path / "law.pdf"))
    assert "Article 1" in text and "Article 2" in text and "filler 79" in text


@pytest.mark.parametrize("words,n", [("One", 1), ("Twelve", 12), ("Twenty-One", 21), ("Forty-First", 41),
                                     ("One Hundred and Five", 105), ("Two Hundred Forty-Five", 245),
                                     ("Seventeenth", 17), ("banana", None)])
def test_words_to_int(words, n):
    assert words_to_int(words) == n


def test_law_chunker_keeps_article_numbers_and_chapters():
    text = parse_file(FIXTURES / "public" / "fixture_labor_law.html")
    chunks = chunk_law(text, "Fixture Labor Law")
    arts = [c.article_no for c in chunks if c.article_no]
    assert arts == ["1", "2", "3", "4"]
    by_no = {c.article_no: c for c in chunks}
    assert by_no["2"].text.startswith("Fixture Labor Law — Article 2\n")
    assert "ninety days" in by_no["2"].text
    assert by_no["3"].metadata["chapter"].startswith("Chapter Two")
    # The cross-reference "Article 2 of this fixture law" stays inside Article 3.
    assert "Article 2 of this fixture law" in by_no["3"].text


@pytest.mark.parametrize("heading", ["Article 7", "Article (7)", "Article 7:", "Article Seven", "ARTICLE 7 -"])
def test_law_heading_variants(heading):
    chunks = chunk_law(f"Article 6\nSix.\n{heading}\nSeven text.", "L")
    assert [c.article_no for c in chunks] == ["6", "7"]


def test_law_cross_reference_line_is_not_a_heading():
    text = "Article 10\nThe wage is due as set out in\nArticle 5 of this Law and the contract.\nArticle 11\nEnd."
    chunks = chunk_law(text, "L")
    assert [c.article_no for c in chunks] == ["10", "11"]
    assert "Article 5 of this Law" in chunks[0].text


def test_long_article_is_split_but_keeps_number():
    body = " ".join(f"Sentence {i} about wages and leave." for i in range(400))
    chunks = chunk_law(f"Article 1\n{body}\nArticle 2\nShort.", "L", max_chars=1000)
    a1 = [c for c in chunks if c.article_no == "1"]
    assert len(a1) > 1 and all(len(c.text) <= 1000 + 40 for c in a1)
    assert "(part 1/" in a1[0].text


def test_contract_chunker_section_refs():
    text = "SERVICES AGREEMENT\n1. DEFINITIONS. Words.\n2. TERM. One year.\n" + "3. FEES. " + "x " * 1200
    chunks = chunk_contract(text, "K", max_chars=800)
    assert chunks[0].section_ref == "1–2"
    assert all(c.section_ref == "3" for c in chunks[1:])


def test_markdown_chunker_uses_headings():
    chunks = chunk_markdown("> SYNTHETIC\n\n## Scope\nA.\n## Leave\nB.", "T")
    assert [c.section_ref for c in chunks] == [None, "Scope", "Leave"]


def test_split_text_respects_limit():
    parts = split_text("word " * 5000, max_chars=500, overlap=50)
    assert all(len(p) <= 500 for p in parts) and len(parts) > 10


def test_hash_embedder_deterministic_normalised():
    e = HashEmbedder()
    a, b = e.embed_documents(["probation period ninety days", "probation period ninety days"])
    assert a.shape == (1024,) and np.allclose(a, b) and np.isclose(np.linalg.norm(a), 1.0)
    q = e.embed_query("probation period")
    assert float(q @ a) > float(q @ e.embed_query("board acquisition codename"))
