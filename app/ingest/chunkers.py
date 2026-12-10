"""Text -> chunks.

* `chunk_law`      splits on article headings ("Article 12", "المادة الثانية عشرة") and keeps
                   the article number, as an integer string in both languages.
* `chunk_contract` splits on numbered sections and keeps the section number.
* `chunk_markdown` splits on Markdown headings (synthetic internal docs).
All of them fall back to `split_text` for oversized units.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.ingest.arabic import match_key, number_tokens, ordinal_to_int

MAX_CHARS = 1800
OVERLAP = 200


@dataclass
class Chunk:
    text: str
    article_no: str | None = None
    section_ref: str | None = None
    metadata: dict = field(default_factory=dict)


# ----------------------------------------------------------------- generic
def split_text(text: str, max_chars: int = MAX_CHARS, overlap: int = OVERLAP) -> list[str]:
    """Greedy paragraph packing; long paragraphs split on sentences, then hard."""
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []
    units: list[str] = []
    for para in re.split(r"\n\s*\n|\n", text):
        para = para.strip()
        if not para:
            continue
        if len(para) <= max_chars:
            units.append(para)
            continue
        for sent in re.split(r"(?<=[.;:!?؛؟])\s+", para):
            while len(sent) > max_chars:
                units.append(sent[:max_chars])
                sent = sent[max_chars - overlap:]
            if sent:
                units.append(sent)
    out: list[str] = []
    cur = ""
    for u in units:
        if cur and len(cur) + 1 + len(u) > max_chars:
            out.append(cur)
            tail = cur[-overlap:] if overlap else ""
            # Start the overlap tail on a word boundary.
            tail = tail[tail.find(" ") + 1:] if " " in tail else tail
            # Never let the overlap push a chunk over the limit.
            cur = f"{tail}\n{u}" if tail and len(tail) + 1 + len(u) <= max_chars else u
        else:
            cur = f"{cur}\n{u}" if cur else u
    if cur:
        out.append(cur)
    return out


# ----------------------------------------------------------------- laws
_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * (i + 2) for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_ORDINALS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
    "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13,
    "fourteenth": 14, "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18,
    "nineteenth": 19, "twentieth": 20, "thirtieth": 30, "fortieth": 40, "fiftieth": 50,
    "sixtieth": 60, "seventieth": 70, "eightieth": 80, "ninetieth": 90, "hundredth": 100,
}


def words_to_int(words: str) -> int | None:
    """'One Hundred and Twenty-Three' -> 123, 'Forty-First' -> 41. None if not a number."""
    tokens = [t for t in re.split(r"[\s\-]+", words.lower().strip()) if t and t != "and"]
    if not tokens:
        return None
    total = cur = 0
    for t in tokens:
        if t in _UNITS:
            cur += _UNITS[t]
        elif t in _TENS:
            cur += _TENS[t]
        elif t == "hundred":
            cur = (cur or 1) * 100
        elif t == "thousand":
            total += (cur or 1) * 1000
            cur = 0
        elif t in _ORDINALS:
            v = _ORDINALS[t]
            cur = (cur or 1) * 100 if v == 100 else cur + v
        else:
            return None
    return total + cur


_NUM_WORD = (r"(?:(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
             r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|"
             r"eighty|ninety|hundred|thousand|and|first|second|third|fourth|fifth|sixth|seventh|eighth|"
             r"ninth|tenth|eleventh|twelfth|thirteenth|fourteenth|fifteenth|sixteenth|seventeenth|"
             r"eighteenth|nineteenth|twentieth|thirtieth|fortieth|fiftieth|sixtieth|seventieth|"
             r"eightieth|ninetieth|hundredth)[\s\-]*)+")

# A heading is "Article 12", "Article (12)", "Article 12:", "Article Twelve",
# "Article Twelve:" ... either alone on its line, or followed by ':', '.', '-' and text.
# "Article 12 of this Law ..." (a cross-reference wrapped onto a new line) is NOT a heading.
ARTICLE_RE = re.compile(
    r"^[ \t]*Article[ \t]*[\(\[]?[ \t]*(?P<num>\d{1,4}|" + _NUM_WORD + r")[ \t]*[\)\]]?[ \t]*"
    r"(?:(?P<sep>[:.\-–—])[ \t]*(?P<rest>.*))?$",
    re.IGNORECASE | re.MULTILINE,
)
CHAPTER_RE = re.compile(
    r"^[ \t]*(?P<kind>CHAPTER|Chapter|PART|Part)[ \t]+(?P<label>\d{1,3}|[IVXLC]{1,6}|(?i:" + _NUM_WORD + r"))"
    r"[ \t]*(?:[:.\-–—][ \t]*(?P<title>.{0,120}))?$",
    re.MULTILINE,
)


def _article_number(raw: str) -> int | None:
    raw = raw.strip()
    return int(raw) if raw.isdigit() else words_to_int(raw)


# Arabic headings are matched on match_key() lines (alef forms, ta marbuta and
# Arabic-Indic digits folded), then sliced from the original text.
_AR_SEP = ":.-–—"
_AR_DIGITS = re.compile(r"[\(\[]?[ \t]*(\d{1,4})[ \t]*[\)\]]?")


def _ar_heading(key_line: str, word: str) -> int | None:
    """Number of an Arabic heading line such as 'الماده الثانيه عشره:' (match_key form), or None.

    Like the English rule: the number must be alone on the line or followed by a separator,
    so a cross-reference ('المادة الخامسة من هذا النظام') is not a heading.
    """
    line = key_line.strip()
    if not line.startswith(word):
        return None
    rest = line[len(word):].strip()
    m = _AR_DIGITS.match(rest)
    if m:
        n, tail = int(m.group(1)), rest[m.end():].strip()
    else:
        tokens = rest.split()
        k = number_tokens([t.rstrip(_AR_SEP) for t in tokens])
        # A separator glued to a number word ("الأولى:") ends the number there.
        k = next((i + 1 for i in range(k) if tokens[i][-1] in _AR_SEP), k)
        if k == 0:
            return None
        n = ordinal_to_int(" ".join(t.rstrip(_AR_SEP) for t in tokens[:k]))
        if n is None:
            return None
        glued = tokens[k - 1][-1] if tokens[k - 1][-1] in _AR_SEP else ""
        tail = (glued + " " + " ".join(tokens[k:])).strip()
    if tail and tail[0] not in _AR_SEP:
        return None
    return n


def _lines(text: str):
    pos = 0
    for line in text.split("\n"):
        yield pos, line
        pos += len(line) + 1


def _law_heads(text: str, lang: str) -> list[tuple[int, int, int]]:
    """(start, end_of_heading, number) per article. Numbers must strictly increase, so a stray
    heading-like line (e.g. a cross-reference after a PDF line wrap) does not start an article."""
    heads: list[tuple[int, int, int]] = []
    last = 0
    if lang == "ar":
        for pos, line in _lines(match_key(text)):
            n = _ar_heading(line, "الماده")
            if n is not None and n > last:
                heads.append((pos, pos + len(line), n))
                last = n
        return heads
    for m in ARTICLE_RE.finditer(text):
        n = _article_number(m.group("num"))
        if n is None or n <= last:
            continue
        heads.append((m.start(), m.end(), n))
        last = n
    return heads


def _law_chapters(text: str, lang: str) -> list[tuple[int, int, str]]:
    """(start, end, label) of chapter / part headings ("Chapter Two: ...", "الفصل الثاني")."""
    if lang == "ar":
        out = []
        for pos, line in _lines(match_key(text)):
            if any(_ar_heading(line, w) is not None for w in ("الباب", "الفصل")):
                out.append((pos, pos + len(line), text[pos:pos + len(line)].strip()))
        return out
    return [(m.start(), m.end(), f"{m.group('kind').title()} {m.group('label')}"
             + (f": {m.group('title').strip()}" if (m.group("title") or "").strip() else ""))
            for m in CHAPTER_RE.finditer(text)]


_LAW_WORDS = {"en": ("Article", "Preamble", "part"), "ar": ("المادة", "الديباجة", "جزء")}


def chunk_law(text: str, law_title: str, max_chars: int = MAX_CHARS, lang: str = "en") -> list[Chunk]:
    """Split a law into article-level chunks; each chunk keeps its article number."""
    heads = _law_heads(text, lang)
    chapter_spans = _law_chapters(text, lang)
    article_word, preamble_word, part_word = _LAW_WORDS["ar" if lang == "ar" else "en"]

    def chapter_at(pos: int) -> str | None:
        current = None
        for start, _end, label in chapter_spans:
            if start > pos:
                break
            current = label
        return current

    def without_chapters(start: int, stop: int) -> str:
        """Article text minus chapter headings inside it: those belong to the next article."""
        pieces, cur = [], start
        for c_start, c_end, _ in chapter_spans:
            if start <= c_start < stop:
                pieces.append(text[cur:c_start])
                cur = c_end
        pieces.append(text[cur:stop])
        return re.sub(r"\n{3,}", "\n\n", "".join(pieces)).strip()

    chunks: list[Chunk] = []
    if not heads:
        for i, part in enumerate(split_text(text, max_chars)):
            chunks.append(Chunk(f"{law_title}\n{part}", metadata={"part": i, "unstructured": True}))
        return chunks

    preamble = text[: heads[0][0]].strip()
    for i, part in enumerate(split_text(preamble, max_chars)):
        chunks.append(Chunk(f"{law_title} — {preamble_word}\n{part}", section_ref="preamble", metadata={"part": i}))

    for idx, (start, _end, n) in enumerate(heads):
        stop = heads[idx + 1][0] if idx + 1 < len(heads) else len(text)
        body = without_chapters(start, stop) if idx + 1 < len(heads) else text[start:stop].strip()
        chapter = chapter_at(start)
        parts = split_text(body, max_chars)
        for p, part in enumerate(parts):
            suffix = f" ({part_word} {p + 1}/{len(parts)})" if len(parts) > 1 else ""
            header = f"{law_title} — {article_word} {n}{suffix}"
            meta = {"part": p, "parts": len(parts)}
            if chapter:
                meta["chapter"] = chapter
            chunks.append(Chunk(f"{header}\n{part}", article_no=str(n), metadata=meta))
    return chunks


# ----------------------------------------------------------------- contracts
SECTION_RE = re.compile(
    r"^[ \t]*(?:(?:ARTICLE|Article|SECTION|Section)[ \t]+(?P<a>[0-9IVXLC]+(?:\.\d+)*)"
    r"|(?P<n>[1-9]\d?(?:\.\d{1,2}){0,3})[.)]?)[ \t]+(?=[A-Z(\"“])",
    re.MULTILINE,
)


def chunk_contract(text: str, title: str, max_chars: int = MAX_CHARS) -> list[Chunk]:
    marks = [(m.start(), m.group("a") or m.group("n")) for m in SECTION_RE.finditer(text)]
    units: list[tuple[str | None, str]] = []
    if not marks or marks[0][0] > 0:
        units.append((None, text[: marks[0][0] if marks else len(text)]))
    for i, (start, ref) in enumerate(marks):
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        units.append((ref, text[start:stop]))

    chunks: list[Chunk] = []
    buf, refs = "", []

    def flush() -> None:
        nonlocal buf, refs
        if buf.strip():
            ref = None if not refs else (refs[0] if len(refs) == 1 else f"{refs[0]}–{refs[-1]}")
            chunks.append(Chunk(f"{title}\n{buf.strip()}", section_ref=ref))
        buf, refs = "", []

    for ref, body in units:
        body = body.strip()
        if not body:
            continue
        if len(body) > max_chars:
            flush()
            for p, part in enumerate(split_text(body, max_chars)):
                chunks.append(Chunk(f"{title}\n{part}", section_ref=ref, metadata={"part": p}))
            continue
        if buf and len(buf) + len(body) + 1 > max_chars:
            flush()
        buf = f"{buf}\n{body}" if buf else body
        if ref:
            refs.append(ref)
    flush()
    return chunks


# ----------------------------------------------------------------- markdown
_MD_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+)$", re.MULTILINE)


def chunk_markdown(text: str, title: str, max_chars: int = MAX_CHARS) -> list[Chunk]:
    marks = [(m.start(), m.group(2).strip()) for m in _MD_HEADING.finditer(text)]
    sections: list[tuple[str | None, str]] = []
    if not marks or marks[0][0] > 0:
        sections.append((None, text[: marks[0][0] if marks else len(text)]))
    for i, (start, heading) in enumerate(marks):
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        sections.append((heading, text[start:stop]))
    chunks: list[Chunk] = []
    for heading, body in sections:
        for p, part in enumerate(split_text(body, max_chars)):
            chunks.append(Chunk(f"{title}\n{part}", section_ref=heading, metadata={"part": p}))
    return chunks
