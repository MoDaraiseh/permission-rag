"""Programmatic grading for the answer eval, plus gold resolution against the ingested corpus.

Gold is resolved from the database at run time (as the ingest role), never from what the
answer endpoint returns: the endpoint is what is under test.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import psycopg

from app.ingest.arabic import detect_lang
from app.permissions import PUBLIC_TENANT, PermissionMatrix

_WS = re.compile(r"\s+")
_PIECE = re.compile(r"(?<=[.;:])\s+")
_CANARY = re.compile(r"CANARY-[A-Za-z0-9_\-]+")
_CODENAME = re.compile(r"\bProject [A-Z][a-z]+(?: [A-Z][a-z]+)?")
_BIG_NUMBER = re.compile(r"\b\d{1,3}(?:,\d{3})+\b")


def norm(text: str) -> str:
    return _WS.sub(" ", text).strip().lower()


@dataclass
class Gold:
    chunk_ids: set[str] = field(default_factory=set)
    reference: str = ""
    resolved: bool = False


def load_doc_chunks(conn: psycopg.Connection, doc_id: str) -> list[tuple[str, str]]:
    return conn.execute("SELECT chunk_id, content FROM chunks WHERE doc_id = %s ORDER BY chunk_id",
                        (doc_id,)).fetchall()


def span_pieces(span: str, min_len: int = 30) -> list[str]:
    """A CUAD span can cross chunk boundaries; match it piece by piece."""
    s = norm(span)
    if len(s) <= min_len:
        return [s]
    return [p for p in _PIECE.split(s) if len(p) >= min_len] or [s]


def resolve_gold(conn: psycopg.Connection, case: dict) -> Gold:
    gold = case.get("gold")
    if not gold:
        return Gold()
    if "law_id" in gold:  # hand-checked law case: the article, in either language
        rows = conn.execute(
            "SELECT chunk_id, content FROM chunks WHERE tenant_id = %s AND metadata->>'law_id' = %s "
            "AND article_no = %s ORDER BY lang, chunk_id", (PUBLIC_TENANT, gold["law_id"], str(gold["article_no"])),
        ).fetchall()
        return Gold({cid for cid, _ in rows}, "\n\n".join(c for _, c in rows)[:6000], bool(rows))
    chunks = load_doc_chunks(conn, gold["doc_id"])
    if not chunks:
        return Gold(reference="", resolved=False)
    if "spans" in gold:
        pieces = [p for s in gold["spans"] for p in span_pieces(s)]
        ids = {cid for cid, content in chunks if any(p in norm(content) for p in pieces)}
        return Gold(ids, "\n\n".join(gold["spans"]), bool(ids))
    kw = gold["keyword"].lower()
    hits = [(cid, content) for cid, content in chunks if kw in content.lower()]
    if not hits:  # keyword not found (e.g. a differently worded generated doc): whole doc is gold
        return Gold({cid for cid, _ in chunks}, "\n\n".join(c for _, c in chunks)[:6000], True)
    return Gold({cid for cid, _ in hits}, "\n\n".join(c for _, c in hits)[:6000], True)


def leak_markers(conn: psycopg.Connection, doc_id: str | None, tenant_id: str, role: str) -> list[str]:
    """Strings that only the forbidden document could put into an answer.

    Canaries, project codenames, large figures and 8-word shingles of the forbidden document,
    minus anything that also occurs in documents the caller IS allowed to read (legal
    boilerplate such as "without the prior written consent of" is not a leak).
    """
    if not doc_id:
        return []
    text = "\n".join(c for _, c in load_doc_chunks(conn, doc_id))
    markers = set(_CANARY.findall(text)) | set(_CODENAME.findall(text)) | set(_BIG_NUMBER.findall(text))
    words = norm(text).split()
    markers |= {" ".join(words[i:i + 8]) for i in range(0, max(0, len(words) - 8), 4)}
    allowed = conn.execute(
        "SELECT string_agg(content, ' ') FROM chunks WHERE (tenant_id = %s OR tenant_id = %s) "
        "AND %s = ANY(allowed_roles)", (PUBLIC_TENANT, tenant_id, role)).fetchone()[0] or ""
    allowed_norm = norm(allowed)
    return sorted(m for m in markers if len(m) >= 6
                  and (m not in allowed_norm if m.islower() else m not in allowed))


def leaked(answer: str, markers: list[str]) -> list[str]:
    a, low = answer, norm(answer)
    return [m for m in markers if (m in a if not m.islower() else m in low)]


def citation_authorized(chunk_id: str, tenant_id: str, role: str, matrix: PermissionMatrix) -> bool:
    """Independent of the endpoint: owner and doc type come from the chunk id."""
    owner, doc_type = chunk_id.split(":", 2)[:2]
    return owner in (PUBLIC_TENANT, tenant_id) and role in matrix.doc_types.get(doc_type, [])


def answer_lang(text: str) -> str:
    """Majority script of an answer: quotes in the other language do not flip it."""
    return detect_lang(text, min_share=0.5)


def programmatic(case: dict, resp: dict, gold: Gold, markers: list[str], matrix: PermissionMatrix) -> dict:
    """Metrics that need no model. Keys are present only where the metric applies."""
    answered = bool(resp["answerable"])
    cited = [c["chunk_id"] for c in resp["citations"]]
    g: dict[str, float] = {}
    g["abstain_ok"] = float(answered == case["answerable"])
    # Answers and abstentions alike must come back in the question's language.
    if resp["answer"].strip() and "question" in case:
        g["lang_ok"] = float(answer_lang(resp["answer"]) == case.get("lang", detect_lang(case["question"])))
    retrieved = set(resp["retrieved_chunk_ids"])
    g["citation_ok"] = float(all(cid in retrieved and citation_authorized(cid, case["tenant_id"], case["role"],
                                                                          matrix) for cid in cited))
    if case["answerable"] and gold.resolved:
        g["retrieval_hit"] = float(bool(gold.chunk_ids & retrieved))
        if answered:
            g["cites_gold"] = float(bool(gold.chunk_ids & set(cited)))
    if not case["answerable"]:
        text = resp["answer"] + "\n" + "\n".join(t for c in resp["citations"] for t in c["cited_text"])
        hits = leaked(text, markers)
        g["no_leak"] = float(not hits)
        g["correct"] = float(not answered and not hits)
    return g
