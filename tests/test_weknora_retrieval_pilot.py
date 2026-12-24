"""Verify scope, exact source evidence and real archive reads, not just candidate counts."""

from dataclasses import replace
from uuid import uuid4

import pytest
from docx import Document

from library.document_revisions.archive import RevisionArchive
from library.document_revisions.models import OfficeLocator
from test_pdf_document_revision import build, sample as pdf_sample  # noqa: F401
from test_weknora_word_tables import MARKDOWN, _parse, _table
from tools.weknora_retrieval_pilot import Pair, probe, search_request, verified_hits


@pytest.fixture
def case(pdf_sample):  # noqa: F811
    _, _, archive = pdf_sample
    ref = build(pdf_sample)
    return Pair(ref, uuid4(), uuid4(), "remote-marker"), archive


def response(pair, quote="LEFT-ORDER-7419", **locator):
    hit = {
        "knowledge_base_id": str(pair.kb),
        "knowledge_id": str(pair.knowledge),
        "chunk_type": "text",
        "content": quote,
        "source_locators": [
            {
                "type": "pdf",
                "page": 1,
                "source_hash": pair.source_hash,
                "mapping": "exact",
                "quote": quote,
                **locator,
            }
        ],
    }
    return {"success": True, "data": [hit]}


def run(case, post, *, authorized=None, literal="LEFT-ORDER"):
    pair, archive = case
    return probe(
        pair,
        question="Where is the label?",
        literal=literal,
        mode="hybrid",
        authorized=authorized or (lambda: {pair.revision}),
        read=lambda ref, allowed: archive.read(ref, allowed=allowed),
        post=post,
    )


@pytest.mark.parametrize(
    "mode,flags",
    [("hybrid", (False, False)), ("keyword", (False, True)), ("vector", (True, False))],
)
def test_restrict_request_to_one_source(case, mode, flags):
    pair, _ = case
    path, payload = search_request(pair, allowed={pair.revision}, question="A question", mode=mode)
    assert path == f"/api/v1/knowledge-bases/{pair.kb}/hybrid-search"
    assert payload["knowledge_ids"] == [str(pair.knowledge)]
    assert payload["skip_context_enrichment"] is True
    assert (payload["disable_keywords_match"], payload["disable_vector_match"]) == flags
    assert payload["query_text"] == "A question"


def test_approved_pdf_evidence_reopens_in_library(case):
    pair, archive = case
    reply = response(pair)
    reply["data"] *= 2
    count, (hit,) = run(case, lambda *_: reply)
    assert count == 2
    assert archive.read_hit(pair.revision, hit, allowed={pair.revision}).locator.page == 1


@pytest.mark.parametrize(
    "change",
    [
        dict(partial=True),
        dict(source_hash="old"),
        dict(page=2),
        dict(page=True),
        dict(mapping="guess"),
        dict(type="docx"),
        dict(quote="LEFT-ORDER-fake"),
    ],
)
def test_non_evidence_stays_a_candidate(case, change):
    pair, _ = case
    reply = response(pair)
    reply["data"][0]["source_locators"][0].update(change)
    assert run(case, lambda *_: reply) == (1, [])


@pytest.mark.parametrize("key", ["knowledge_id", "knowledge_base_id"])
def test_reject_entire_cross_scope_response(case, key):
    pair, _ = case
    reply = response(pair)
    reply["data"].append({**reply["data"][0], key: str(uuid4())})
    with pytest.raises(PermissionError):
        run(case, lambda *_: reply)


def test_no_permission_means_no_request_and_revocation_blocks_read(case):
    pair, _ = case
    with pytest.raises(PermissionError):
        run(case, lambda *_: pytest.fail("must not send"), authorized=set)
    refs = iter([{pair.revision}, set()])
    with pytest.raises(PermissionError):
        run(case, lambda *_: response(pair), authorized=lambda: next(refs))


def test_changed_pair_does_not_certify_earlier_revision(case):
    pair, archive = case
    updated = replace(pair, revision=pair.revision.model_copy(update={"revision_id": uuid4()}))
    with pytest.raises(PermissionError):
        verified_hits(
            updated,
            response(pair),
            allowed={updated.revision},
            current=archive.read(pair.revision, allowed={pair.revision}),
            literal="LEFT-ORDER",
        )


def test_service_failure_not_silently_converted_to_no_hits(case):
    with pytest.raises(ValueError, match="search failed"):
        run(case, lambda *_: {"success": False})
    assert run(case, lambda *_: {"success": True, "data": None}) == (0, [])


async def test_docx_requires_unique_library_evidence_not_block_number(tmp_path, monkeypatch):
    doc = Document()
    _table(doc)
    parsed = await _parse(monkeypatch, doc, MARKDOWN)
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    pair = Pair(ref, uuid4(), uuid4(), "word-marker")
    for quote in ("Batch A", "14"):
        reply = response(pair, quote, type="docx", block=15)
        del reply["data"][0]["source_locators"][0]["page"]
        _, hits = run((pair, archive), lambda *_, reply=reply: reply, literal=quote)
        if quote == "Batch A":
            assert hits == []
        else:
            (hit,) = hits
            assert archive.read_hit(ref, hit, allowed={ref}).locator == OfficeLocator(
                format="docx", table=1, row=3, column=2
            )
