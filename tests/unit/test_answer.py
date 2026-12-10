"""Answer generation: citation parsing, verification and rendering (no database, no network)."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from app.answer.generators import (
    ABSTAIN_MARKER,
    Citation,
    ClaudeAnswerer,
    Draft,
    ExtractiveAnswerer,
    Segment,
    split_blocks,
)
from app.answer.service import render, verify_citations
from app.retrieval.retriever import IntegrityViolation, RetrievedChunk


def _chunk(cid: str, content: str, **kw) -> RetrievedChunk:
    return RetrievedChunk(cid, cid.split("#")[0], "tenant_alpha", ["legal"], "src", kw.get("doc_type", "contract"),
                          False, kw.get("article_no"), kw.get("section_ref", "7.1"), content, 0.9,
                          {"title": kw.get("title", "Supply Agreement")})


CHUNKS = [
    _chunk("tenant_alpha:contract:supply#0003",
           "7.1 Governing Law. This Agreement is governed by the laws of the State of New York. "
           "Venue lies in New York County."),
    _chunk("tenant_alpha:contract:supply#0004", "8.2 Term. The initial term is three (3) years.\nIt renews yearly."),
]


def test_split_blocks_covers_the_chunk():
    blocks = split_blocks(CHUNKS[0].content)
    assert len(blocks) == 3
    assert "".join(blocks).replace(" ", "") == CHUNKS[0].content.replace(" ", "")


def test_build_content_sends_one_search_result_per_chunk_with_chunk_id_as_source():
    content = ClaudeAnswerer.build_content("Which law governs?", CHUNKS)
    assert [c["type"] for c in content] == ["search_result", "search_result", "text"]
    assert content[0]["source"] == CHUNKS[0].chunk_id
    assert content[0]["citations"] == {"enabled": True}
    assert content[0]["title"] == "Supply Agreement, section 7.1"
    assert [b["text"] for b in content[1]["content"]] == split_blocks(CHUNKS[1].content)
    assert content[-1]["text"].endswith("Which law governs?")


def _response(blocks, stop_reason="end_turn"):
    return NS(content=blocks, stop_reason=stop_reason, model="claude-opus-5-5", stop_details=None,
              usage=NS(model_dump=lambda **_: {"input_tokens": 10, "output_tokens": 5}))


def _text(text, cites=()):
    return NS(type="text", text=text, citations=list(cites))


def _cite(idx, start, end, chunks=CHUNKS):
    blocks = split_blocks(chunks[idx].content)
    return NS(type="search_result_location", search_result_index=idx, source=chunks[idx].chunk_id,
              start_block_index=start, end_block_index=end, cited_text="".join(blocks[start:end]))


def _answerer(response) -> ClaudeAnswerer:
    a = ClaudeAnswerer("claude-opus-5-5")
    a._client = NS(beta=NS(messages=NS(create=lambda **kw: response)))
    return a


def test_claude_answer_maps_citations_to_chunks():
    resp = _response([NS(type="thinking", thinking=""), _text("New York law governs", [_cite(0, 1, 2)]),
                      _text(".")])
    draft = _answerer(resp).answer("Which law governs?", CHUNKS)
    assert draft.answerable and draft.model == "claude-opus-5-5"
    verify_citations(draft, CHUNKS)
    text, sources = render(draft, CHUNKS)
    assert text == "New York law governs [1]."
    assert [s.chunk.chunk_id for s in sources] == [CHUNKS[0].chunk_id]


@pytest.mark.parametrize("blocks,stop,reason", [
    ([_text(ABSTAIN_MARKER)], "end_turn", "insufficient_evidence"),
    ([_text("New York law governs.")], "end_turn", "uncited_answer"),
    ([], "refusal", "model_declined"),
])
def test_claude_abstains(blocks, stop, reason):
    draft = _answerer(_response(blocks, stop)).answer("q", CHUNKS)
    assert not draft.answerable and draft.reason == reason and draft.segments == []


def test_claude_citation_outside_retrieved_set_is_rejected():
    bad = _cite(0, 0, 1)
    bad.source = "tenant_beta:contract:other#0001"
    with pytest.raises(ValueError):
        _answerer(_response([_text("x", [bad])])).answer("q", CHUNKS)


def test_no_sources_means_no_model_call():
    a = ClaudeAnswerer("claude-opus-5-5")
    a._client = NS(beta=NS(messages=NS(create=lambda **kw: pytest.fail("model called without sources"))))
    assert a.answer("q", []).reason == "no_authorised_sources"


@pytest.mark.parametrize("citation", [
    Citation(5, 0, 1, "x"),                                  # chunk index outside the retrieved set
    Citation(0, 2, 9, "Venue lies in New York County."),     # block range out of bounds
    Citation(0, 0, 1, "This Agreement is governed by Delaware law."),  # text not in the chunk
])
def test_verify_citations_rejects_forged_citations(citation):
    draft = Draft(True, [Segment("x", [citation])], "test")
    with pytest.raises(IntegrityViolation):
        verify_citations(draft, CHUNKS)


def test_verify_citations_rejects_uncited_answer():
    with pytest.raises(IntegrityViolation):
        verify_citations(Draft(True, [Segment("x")], "test"), CHUNKS)


def test_extractive_answers_with_cited_sentences_and_abstains_without_overlap():
    a = ExtractiveAnswerer()
    draft = a.answer("Which laws govern this Agreement?", CHUNKS)
    assert draft.answerable
    verify_citations(draft, CHUNKS)
    assert "State of New York" in render(draft, CHUNKS)[0]
    assert not a.answer("What is the parental leave allowance?", CHUNKS).answerable
    assert a.answer("anything", []).reason == "no_authorised_sources"
