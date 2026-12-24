"""Regression cases for the two isolated private reader budgets and scan routing."""

import asyncio
from io import BytesIO
import time

import pytest
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, NameObject

from library.share_index.body import BodyQueue, Plan
from library.share_index.extract import extract
from test_pdf_document_revision import mixed_pdf
from test_share_body import SCOPE, Session, publish, store as fixture_store
from test_share_docreader import live_runtime as fixture_runtime

store = fixture_store
live_runtime = fixture_runtime


def test_image_probe_does_not_decode_the_scan_overlay_as_text():
    from pypdf import PdfReader
    from library.share_index.docreader import _missing_page_kind

    writer = PdfWriter(BytesIO(mixed_pdf()))
    page = writer.pages[1]
    overlay = DecodedStreamObject()
    overlay.set_data(b"BT /F1 10 Tf 3 Tr 12 12 Td <00fe00ff> Tj ET")
    page[NameObject("/Contents")] = ArrayObject(
        [page.raw_get("/Contents"), writer._add_object(overlay)]
    )
    output = BytesIO()
    writer.write(output)
    assert _missing_page_kind(PdfReader(output).pages[1]) == "image"


async def test_retry_wave_does_not_mix_with_new_files(store, monkeypatch):
    store.bodies = BodyQueue(store, Plan(SCOPE, "Alpha", 4))
    files = {f"active/Alpha/data/{i}.docx": bytes([i]) for i in range(6)}
    publish(store, {p: (data, 1) for p, data in files.items()})
    store.bodies.batch()
    with store._transaction() as db:
        db.execute("UPDATE body_job SET attempts=1 WHERE path!=?", (next(iter(files)),))
    calls = []

    async def parse(path, data, *, isolated_memory, source_sync, recovery):
        assert isolated_memory and source_sync
        calls.append(recovery)
        await asyncio.sleep(0)
        return "verified label"

    monkeypatch.setattr("library.share_index.body.extract", parse)
    batches = []
    while work := store.bodies.batch():
        batches.append(len(work[1]))
        result = await store.bodies.collect(Session(files), work, time.monotonic() + 20, True)
        store.bodies.publish(result)
    assert batches == [1, 2, 2, 1]
    assert calls == [False] + [True] * 5
    assert store.bodies.peak == 2 and len(store.search("verified label")) == 6


async def test_no_recovery_for_unprotected_or_manual_reader():
    for private, sync in [(False, True), (True, False)]:
        with pytest.raises(ValueError, match="protected"):
            await extract(
                "a.pdf", b"%PDF", recovery=True, isolated_memory=private, source_sync=sync
            )


@pytest.mark.parametrize("mode", ["visible", "hidden", "offpage", "page_number"])
async def test_full_page_scan_preserves_only_verified_visible_layer(mode, live_runtime):
    writer = PdfWriter(BytesIO(mixed_pdf()))
    page = writer.pages[1]
    layer = DecodedStreamObject()
    value = "2" if mode == "page_number" else "EVIDENCE123"
    x = 900 if mode == "offpage" else 32
    layer.set_data(
        f"BT /F1 12 Tf {3 if mode == 'hidden' else 0} Tr {x} 40 Td ({value}) Tj ET".encode()
    )
    page[NameObject("/Contents")] = ArrayObject(
        [page.raw_get("/Contents"), writer._add_object(layer)]
    )
    data = BytesIO()
    writer.write(data)
    text = await extract("joined.pdf", data.getvalue(), source_sync=True)
    assert ("[Page 2]" in text) == (mode == "visible")
    assert ("EVIDENCE123" in text) == (mode == "visible")
    assert "GRID-REF-5281" in text and "[Page 3]" in text
