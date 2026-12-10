"""Model routing rules, cache keys and serialisation, cost computation (no database, no network)."""
from __future__ import annotations

import pytest

from app.answer.cache import AnswerCache, draft_from_json, draft_to_json, evidence_fingerprint
from app.answer.generators import Citation, Draft, Segment
from app.answer.pricing import cost_usd
from app.answer.router import FixedRouter, RouterRules, RuleRouter, get_router
from app.retrieval.retriever import RetrievedChunk


def _chunk(cid: str, tenant: str = "tenant_alpha", doc_type: str = "contract", content: str = "Text.",
           pv: int = 1) -> RetrievedChunk:
    return RetrievedChunk(cid, cid.split("#")[0], tenant, ["legal"], "src", doc_type, tenant != "public",
                          None, None, content, 0.9, {}, permissions_version=pv)


ONE_DOC = [_chunk("tenant_alpha:contract:a#0001"), _chunk("tenant_alpha:contract:a#0002")]
router = RuleRouter()


# ----------------------------------------------------------------- router
@pytest.mark.parametrize("question", [
    "What is the governing law of the supply agreement?",
    "How many days' notice does the customer need to give to terminate?",
    "Who are the parties to the distribution agreement?",
])
def test_single_fact_lookups_go_to_the_simple_model(question):
    r = router.route(question, ONE_DOC)
    assert (r.rule, r.tier, r.model) == ("simple", "simple", "claude-sonnet-5-5")


@pytest.mark.parametrize(("question", "rule"), [
    ("What is the term? And can it be renewed?", "multi_part"),
    ("List 1) the term 2) the notice period", "multi_part"),
    ("What is the cap on liability, and when does the agreement expire?", "multi_part"),
    ("Compare the termination rights of both parties.", "reasoning"),
    ("Why can the supplier suspend deliveries?", "reasoning"),
    ("Explain the exclusivity clause.", "reasoning"),
    ("What happens if the customer pays late?", "reasoning"),
])
def test_wording_routes_to_the_complex_model(question, rule):
    r = router.route(question, ONE_DOC)
    assert (r.rule, r.tier, r.model) == (rule, "complex", "claude-opus-5-5")


def test_law_plus_company_documents_is_complex():
    chunks = [_chunk("public:law:labor#0074", tenant="public", doc_type="law"), *ONE_DOC]
    assert router.route("What is the probation period?", chunks).rule == "law_and_private"


def test_only_lower_ranked_evidence_does_not_count():
    chunks = [*ONE_DOC, _chunk("tenant_alpha:contract:a#0003"), _chunk("tenant_alpha:contract:a#0004"),
              _chunk("public:law:labor#0074", tenant="public", doc_type="law")]  # 5th: outside top_n=4
    assert router.route("What is the probation period?", chunks).rule == "simple"


def test_many_documents_is_complex():
    chunks = [_chunk(f"tenant_alpha:contract:{d}#0001") for d in "abc"]
    assert router.route("What is the notice period?", chunks).rule == "multi_document"


def test_long_question_is_complex():
    q = "What is the notice period " + "for the supplier under the agreement " * 6
    assert router.route(q, ONE_DOC).rule == "long_question"


def test_no_evidence_needs_no_model():
    r = router.route("Compare everything?", [])
    assert (r.rule, r.tier) == ("no_evidence", "none")


def test_rules_are_configurable_and_fixed_router_ignores_input():
    custom = RuleRouter(RouterRules(simple_model="claude-haiku-5-5", complex_model="claude-opus-5-5"))
    assert custom.route("Who are the parties?", ONE_DOC).model == "claude-haiku-5-5"
    assert FixedRouter("claude-opus-5-5").route("Who?", ONE_DOC).model == "claude-opus-5-5"
    assert isinstance(get_router("fixed", "m", "s", "c"), FixedRouter)
    with pytest.raises(ValueError):
        get_router("llm", "m", "s", "c")


# ----------------------------------------------------------------- cache key + draft
def test_evidence_fingerprint_covers_order_content_and_permissions():
    a, b = _chunk("t:c:a#1", content="One."), _chunk("t:c:b#1", content="Two.")
    base = evidence_fingerprint([a, b])
    assert evidence_fingerprint([_chunk("t:c:a#1", content="One."), _chunk("t:c:b#1", content="Two.")]) == base
    assert evidence_fingerprint([b, a]) != base  # citations are positional
    assert evidence_fingerprint([_chunk("t:c:a#1", content="One!"), b]) != base  # edited content
    assert evidence_fingerprint([_chunk("t:c:a#1", content="One.", pv=2), b]) != base  # permissions changed
    assert evidence_fingerprint([a]) != base


def test_draft_round_trips_through_json():
    d = Draft(True, [Segment("Governed by New York law. ", [Citation(0, 1, 2, "governed by the laws of NY.")]),
                     Segment("Term is 3 years.", [])],
              "claude", "claude-sonnet-5-5", None, {"input_tokens": 10, "output_tokens": 5}, "end_turn")
    assert draft_from_json(draft_to_json(d)) == d


def test_cache_rejects_a_loose_threshold():
    with pytest.raises(ValueError):
        AnswerCache(1, min_similarity=0.5)


# ----------------------------------------------------------------- cost
def test_cost_uses_model_prices_and_prompt_cache_multipliers():
    assert cost_usd("claude-opus-5-5", {"input_tokens": 1_000_000}) == pytest.approx(4.0)
    assert cost_usd("claude-sonnet-5-5", {"output_tokens": 1_000_000}) == pytest.approx(10.0)
    assert cost_usd("claude-sonnet-5-5", {"cache_read_input_tokens": 1_000_000,
                                          "cache_creation_input_tokens": 1_000_000}) == pytest.approx(0.2 + 2.5)
    assert cost_usd("extractive-v1", {"input_tokens": 5}) == 0.0
    assert cost_usd(None, None) == 0.0
