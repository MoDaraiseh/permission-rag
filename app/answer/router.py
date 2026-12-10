"""Rule-based model routing: a cheaper model for simple lookups, the strongest for the rest.

The router looks only at the question text and at the chunks that permission-aware
retrieval already returned for this caller, so it never sees anything the caller
could not see. It is deterministic and free (no model call), and every decision
carries the rule that fired plus the features it used, which go into the audit row
and the metrics table so routes can be compared in the eval and on the dashboard.

Rules, first match wins:
  multi_part        several questions in one ("...? ...?", "1) ... 2) ...", "; and what ...")
  reasoning         comparison / explanation / analysis wording ("compare", "why", "explain", ...)
  law_and_private   the top results mix the public law layer with the tenant's own documents,
                    i.e. the answer has to relate a law to a company document
  multi_document    the top results come from many different documents
  long_question     long questions tend to carry several constraints
  simple            everything else: single-fact lookups -> simple model

The thresholds are starting points, to be tuned with the answer eval (evals/run.py
records the route of every case).
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

from app.ingest.arabic import match_key
from app.permissions import PUBLIC_TENANT
from app.retrieval.retriever import RetrievedChunk

_REASONING = re.compile(
    r"\b(compar\w*|differ\w*|versus|vs\.?|explain\w*|why|analy[sz]\w*|implications?|conflicts?|"
    r"consistent|inconsisten\w*|reconcil\w*|interplay|assess\w*|evaluat\w*|trade-?offs?|"
    r"pros and cons|what happens if|what would happen)\b",
    re.IGNORECASE,
)
# Arabic: compare / difference / why / explain / clarify / analyse / what happens if / conflict.
# Matched on match_key() text (alef and ta marbuta folded), as whole words with an optional و prefix.
_REASONING_AR = re.compile(
    r"(?:^|\s)و?(قارن|مقارنه|الفرق|فرق|يختلف|تختلف|لماذا|اشرح|وضح|فسر|حلل|تحليل|ماذا يحدث|ما الذي يحدث|تعارض|يتعارض)"
    r"(?=\s|$|[؟?،,.])"
)
_ENUMERATION = re.compile(r"(?:^|\s)(?:\(?[1-9][.)]|\([a-z]\))\s", re.IGNORECASE)
_JOINED_QUESTION = re.compile(r"[;,]?\s+and\s+(?:what|when|who|how|which|where|is|are|does|do|can)\b",
                              re.IGNORECASE)
# "... وما ..." / "... ومتى ..." / "... وهل ..." / "... وكم ..." : a second question joined by و.
_JOINED_QUESTION_AR = re.compile(r"(?:^|\s)و(?:ما|ماذا|متي|من|كيف|كم|هل|اين|لماذا)(?=\s)")


@dataclass(frozen=True)
class RouterRules:
    simple_model: str = "claude-sonnet-5-5"
    complex_model: str = "claude-opus-5-5"
    top_n: int = 4  # how many top-ranked chunks the evidence rules look at
    multi_document_min: int = 3  # distinct documents among the top_n
    long_question_words: int = 40


@dataclass(frozen=True)
class Route:
    model: str
    rule: str
    tier: str  # "simple" | "complex" | "fixed" | "none"
    features: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


def features(question: str, chunks: list[RetrievedChunk], top_n: int) -> dict:
    top = chunks[:top_n]
    key = match_key(question)
    return {
        "words": len(question.split()),
        "question_marks": question.count("?") + question.count("؟"),
        "enumerated": bool(_ENUMERATION.search(question)) and len(_ENUMERATION.findall(question)) >= 2,
        "joined_question": bool(_JOINED_QUESTION.search(question) or _JOINED_QUESTION_AR.search(key)),
        "reasoning_terms": sorted({m.group(0).lower() for m in _REASONING.finditer(question)}
                                  | {m.group(1) for m in _REASONING_AR.finditer(key)}),
        "top_docs": len({c.doc_id for c in top}),
        "top_has_law": any(c.tenant_id == PUBLIC_TENANT for c in top),
        "top_has_private": any(c.tenant_id != PUBLIC_TENANT for c in top),
        "chunks": len(chunks),
    }


class RuleRouter:
    name = "rules"

    def __init__(self, rules: RouterRules | None = None) -> None:
        self.rules = rules or RouterRules()

    def route(self, question: str, chunks: list[RetrievedChunk]) -> Route:
        r = self.rules
        f = features(question, chunks, r.top_n)
        if not chunks:
            return Route(r.simple_model, "no_evidence", "none", f)  # the answerer abstains without a call

        def complex_(rule: str) -> Route:
            return Route(r.complex_model, rule, "complex", f)

        if f["question_marks"] > 1 or f["enumerated"] or f["joined_question"]:
            return complex_("multi_part")
        if f["reasoning_terms"]:
            return complex_("reasoning")
        if f["top_has_law"] and f["top_has_private"]:
            return complex_("law_and_private")
        if f["top_docs"] >= r.multi_document_min:
            return complex_("multi_document")
        if f["words"] >= r.long_question_words:
            return complex_("long_question")
        return Route(r.simple_model, "simple", "simple", f)


class FixedRouter:
    name = "fixed"

    def __init__(self, model: str) -> None:
        self.model = model

    def route(self, question: str, chunks: list[RetrievedChunk]) -> Route:
        return Route(self.model, "fixed", "fixed", {})


def get_router(kind: str, fixed_model: str, simple_model: str, complex_model: str):
    if kind == "rules":
        return RuleRouter(RouterRules(simple_model=simple_model, complex_model=complex_model))
    if kind == "fixed":
        return FixedRouter(fixed_model)
    raise ValueError(f"unknown ROUTER {kind!r} (expected 'rules' or 'fixed')")
