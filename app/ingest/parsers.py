"""File -> plain text. Handles PDF, HTML, TXT and Markdown."""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from bs4 import BeautifulSoup
from pypdf import PdfReader

from app.ingest import arabic

SUPPORTED_SUFFIXES = {".pdf", ".html", ".htm", ".txt", ".md"}

# Elements that never hold law text on a typical page.
_HTML_DROP = ["script", "style", "noscript", "nav", "header", "footer", "form", "button", "svg", "iframe"]
# Elements that should start a new line when flattened.
_HTML_BLOCK = ["p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "td"]


def normalize_text(text: str) -> str:
    # NFKC also turns Arabic presentation forms (common in PDFs) back into plain letters;
    # arabic.clean drops tatweel and short-vowel marks (see app/ingest/arabic.py).
    text = arabic.clean(unicodedata.normalize("NFKC", text))
    text = text.replace("­", "")              # soft hyphen
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)   # de-hyphenate PDF line wraps
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def parse_pdf(path: Path) -> str:
    reader = PdfReader(str(path))
    pages = [(page.extract_text() or "") for page in reader.pages]
    text = "\n\n".join(pages)
    if not text.strip():
        raise ValueError(f"{path.name}: no extractable text (scanned PDF? OCR is out of scope)")
    text = normalize_text(text)
    if arabic.looks_reversed(text):
        raise ValueError(f"{path.name}: the PDF's Arabic text comes out in reversed (visual) order; "
                         "save the law's web page as HTML instead")
    return text


def parse_html(path: Path) -> str:
    soup = BeautifulSoup(path.read_bytes(), "lxml")
    for tag in soup(_HTML_DROP):
        tag.decompose()
    root = soup.find("main") or soup.find("article") or soup.body or soup
    for tag in root.find_all(_HTML_BLOCK):
        tag.insert_before("\n")
        tag.insert_after("\n")
    text = root.get_text(separator=" ")
    return normalize_text(text)


def parse_file(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return parse_pdf(path)
    if suffix in {".html", ".htm"}:
        return parse_html(path)
    if suffix in {".txt", ".md"}:
        return normalize_text(path.read_text(encoding="utf-8", errors="replace"))
    raise ValueError(f"unsupported file type: {path.name}")
