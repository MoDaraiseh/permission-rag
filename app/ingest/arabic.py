"""Arabic text helpers: language detection, cleanup, matching keys and article numbers.

Saudi laws in Arabic (the authoritative text) number their articles in words, e.g.

    المادة الأولى            1      المادة الحادية عشرة          11
    المادة الحادية والعشرون  21     المادة الخامسة بعد المائة     105
    المادة (١٢)              12     المادة الخامسة والعشرون بعد المائتين  225

`ordinal_to_int` turns those into integers so an Arabic article and its English
translation share the same `article_no`.

Two kinds of normalisation, kept apart on purpose:
  * `clean` changes the STORED text: it only removes tatweel (a stretching glyph)
    and short-vowel diacritics, which BOE texts rarely carry and which would
    otherwise make identical words differ. Letters and digits are kept as written,
    so citations quote the law's own spelling.
  * `match_key` is a 1:1 character mapping (same length as its input) used only for
    pattern matching: alef forms -> ا, ى -> ي, ة -> ه, Arabic-Indic digits -> 0-9.
    Because it keeps positions, a match on the key can slice the original text.
"""
from __future__ import annotations

import re

ARABIC_LETTER = re.compile(r"[ء-يٱ-ۓ]")
LATIN_LETTER = re.compile(r"[A-Za-z]")
_DIACRITICS = re.compile(r"[ً-ٰٟۖ-ۭ]")
_TATWEEL = "ـ"
_KEY_MAP = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه",
    **{chr(0x0660 + i): str(i) for i in range(10)},  # ٠-٩
    **{chr(0x06F0 + i): str(i) for i in range(10)},  # ۰-۹ (Persian forms)
})


def detect_lang(text: str, min_share: float = 0.25) -> str:
    """'ar' when Arabic letters are at least `min_share` of all letters, else 'en'.

    A low threshold so an Arabic question that names an English contract title
    still counts as Arabic.
    """
    ar = len(ARABIC_LETTER.findall(text))
    latin = len(LATIN_LETTER.findall(text))
    if ar + latin == 0:
        return "en"
    return "ar" if ar / (ar + latin) >= min_share else "en"


def clean(text: str) -> str:
    return _DIACRITICS.sub("", text.replace(_TATWEEL, ""))


def match_key(text: str) -> str:
    """Same length as `text`; only for matching (see module docstring)."""
    return text.translate(_KEY_MAP)


def looks_reversed(text: str) -> bool:
    """PDF extraction sometimes emits Arabic lines in visual (reversed) order."""
    key = match_key(text)
    return key.count("هداملا") > key.count("الماده") and key.count("هداملا") >= 2


# ----------------------------------------------------------------- article numbers
# Keys are match_key() forms without the definite article.
_UNITS = {
    "اول": 1, "اولي": 1, "حادي": 1, "حاديه": 1, "ثاني": 2, "ثانيه": 2, "ثالث": 3, "ثالثه": 3,
    "رابع": 4, "رابعه": 4, "خامس": 5, "خامسه": 5, "سادس": 6, "سادسه": 6, "سابع": 7, "سابعه": 7,
    "ثامن": 8, "ثامنه": 8, "تاسع": 9, "تاسعه": 9, "عاشر": 10, "عاشره": 10,
}
_TEEN = {"عشر", "عشره"}  # "الحادية عشرة" = 1 + 10
_TENS = {
    "عشرون": 20, "عشرين": 20, "ثلاثون": 30, "ثلاثين": 30, "اربعون": 40, "اربعين": 40,
    "خمسون": 50, "خمسين": 50, "ستون": 60, "ستين": 60, "سبعون": 70, "سبعين": 70,
    "ثمانون": 80, "ثمانين": 80, "تسعون": 90, "تسعين": 90,
}
_HUNDREDS = {"مائه": 100, "مئه": 100, "مائتان": 200, "مائتين": 200, "مئتان": 200, "مئتين": 200}
for _w, _v in {"ثلاث": 3, "اربع": 4, "خمس": 5, "ست": 6, "سبع": 7, "ثمان": 8, "تسع": 9}.items():
    _HUNDREDS[_w + "مائه"] = _HUNDREDS[_w + "مئه"] = 100 * _v
_MULTIPLIERS = {"ثلاث": 3, "اربع": 4, "خمس": 5, "ست": 6, "سبع": 7, "ثمان": 8, "تسع": 9}
_JOINERS = {"بعد", "و"}


def _number_word(token: str) -> str | None:
    """The number word in a match_key() token after dropping و (and) and ال (the), or None."""
    for t in (token, token[1:] if token.startswith("و") else None):
        if not t:
            continue
        t = t[2:] if t.startswith("ال") and len(t) > 3 else t
        if t in _UNITS or t in _TEEN or t in _TENS or t in _HUNDREDS or t in _MULTIPLIERS or t in _JOINERS:
            return t
    return None


def number_tokens(words: list[str]) -> int:
    """How many leading tokens (match_key forms) spell one ordinal number."""
    n = 0
    while n < len(words) and _number_word(words[n]) is not None:
        n += 1
    while n and _number_word(words[n - 1]) in _JOINERS:  # never end on "بعد" / "و"
        n -= 1
    return n


def ordinal_to_int(words: str) -> int | None:
    """'الخامسة والعشرون بعد المائتين' -> 225. Accepts raw or match_key() text; None if not a number."""
    tokens = match_key(clean(words)).split()
    if not tokens or number_tokens(tokens) != len(tokens):
        return None
    total, seen, pending_mult = 0, False, 0
    for t in (_number_word(t) for t in tokens):
        if t in _JOINERS:
            continue
        if t in _MULTIPLIERS:
            pending_mult = _MULTIPLIERS[t]  # "ثلاث مائة" written as two words
            continue
        if t in _HUNDREDS:
            total += _HUNDREDS[t] * (pending_mult or 1)
            pending_mult = 0
        elif t in _UNITS:
            total += _UNITS[t]
        elif t in _TEEN:
            total += 10
        elif t in _TENS:
            total += _TENS[t]
        seen = True
    return total if seen and not pending_mult else None
