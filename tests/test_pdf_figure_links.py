"""Paddle layout, saved image occurrence, text lookup and scoped image reads."""
import base64
from dataclasses import replace
from types import SimpleNamespace

import pytest

from library.document_revisions.archive import _validate_projection
from library.document_revisions.paddle_ocr import _page
from library.document_revisions.pdf import build_pdf_revision
from test_pdf_document_revision import FIXTURES, frozen_export
from test_pdf_document_revision import sample as fixture_sample


sample = fixture_sample
CAPTIONS = ("1. Figure of the upper calibration target", "2. Figure of the lower calibration target")
BOXES = ([100, 50, 500, 300], [100, 400, 500, 650])


@pytest.fixture
def response():
    images, blocks, text = {}, [], ["Calibration photographs"]
    for i, (box, caption) in enumerate(zip(BOXES, CAPTIONS, strict=True)):
        key = "imgs/img_in_image_box_" + "_".join(map(str, box)) + ".jpg"
        name = ("source_p1_img1.jpg", "source_p1_fig1.jpg")[i]
        images[key] = base64.b64encode((FIXTURES / name).read_bytes()).decode()
        text.extend((f'<div style="text-align: center;"><img src="{key}" /></div>', caption))
        blocks.extend((
            dict(block_label="image", block_bbox=box, block_content=""),
            dict(block_label="vision_footnote", block_bbox=[210, box[3]+5, 410, box[3]+15], block_content=caption),
        ))
    # The mapping must not depend on the response dict's order.
    return {"markdown": {"text": "\n\n".join(text), "images": dict(reversed(list(images.items())))},
            "prunedResult": {"width": 600, "height": 800, "parsing_res_list": blocks}}


def _build(sample, response):
    data, document, archive = sample
    ref = build_pdf_revision(data, document=document, filename="fixture-mixed.pdf", archive=archive,
                             parser=frozen_export, enabled=True, paddle_pages={2: _page(response, 2)})
    return ref, archive.read(ref, allowed={ref})


def test_merged_shards_keep_original_pages_and_figure_links(sample, response, tmp_path):
    from library.document_revisions.archive import RevisionArchive
    from library.document_revisions.sharded_ingest import PdfPart, publish_shards

    data, document, archive = sample
    ref, _ = _build(sample, response)
    final = RevisionArchive(tmp_path / "merged")
    merged = publish_shards(
        [PdfPart(1, 3, archive, ref), PdfPart(4, 6, archive, ref)],
        document=document, filename="merged.pdf", source_size=2 * len(data), total=6,
        archive=final, delivery_id="fixture", config={"ocr_backend": "paddle-layout-v1"},
    )
    revision = final.read(merged, allowed={merged})
    before, after = revision.find_literal(CAPTIONS[0]).hits
    assert before.locator.page == before.figure.locator.page == 2
    assert after.locator.page == after.figure.locator.page == 5
    assert before.figure.asset_id == after.figure.asset_id
    assert before.figure.source_map_id != after.figure.source_map_id
    assert final.read_hit(merged, after, allowed={merged}) == after


@pytest.mark.asyncio
async def test_caption_hit_and_pdf_asset_endpoint(sample, response, monkeypatch):
    from library.api import routes_pdf_revisions as api

    data, doc, archive = sample
    ref, revision = _build(sample, response)
    monkeypatch.setattr(api, "_archive", lambda **_: archive)

    async def source(_):
        async def stream():
            yield data
        return doc, SimpleNamespace(size_bytes=len(data), sha256=doc.sha256, stream=stream())

    monkeypatch.setattr(api, "_source", source)
    view = await api.view(doc.entry_id, ref.revision_id)
    assert view["original_verification"] == "verified"
    figure_ids = []
    for caption, key, box in zip(CAPTIONS, reversed(response["markdown"]["images"]), BOXES, strict=True):
        hit, = revision.find_literal(caption).hits
        assert hit.locator.page == hit.figure.locator.page == 2
        assert hit.figure.locator.bbox == tuple(n / (600 if i % 2 == 0 else 800) for i, n in enumerate(box))
        assert archive.read_hit(ref, hit, allowed={ref}) == hit
        segment, = [s for s in view["segments"] if s["text"] == caption]
        assert segment["figure"] == hit.figure
        result = await api.asset(doc.entry_id, ref.revision_id, hit.figure.asset_id)
        assert result.media_type == "image/jpeg" and result.headers["cache-control"] == "private, no-store"
        assert result.body == base64.b64decode(response["markdown"]["images"][key])
        figure_ids.append(hit.figure.asset_id)
    assert len(set(figure_ids)) == 2
    assert "<div" not in revision.content
    assert revision.find_literal("Calibration photographs").hits[0].figure is None

    a, b = (revision.find_literal(c).hits[0] for c in CAPTIONS)
    rows = tuple(r.model_copy(update={"figure_map_id": b.figure.source_map_id})
                 if r.source_map_id == a.source_map_id else r for r in revision.source_map)
    with pytest.raises(ValueError, match="caption-to-figure"):
        _validate_projection(replace(revision, source_map=rows))


async def test_large_revision_reads_archive_and_streams_verified_original_page(
    sample, response, monkeypatch, tmp_path,
):
    from io import BytesIO

    from fastapi import HTTPException
    from PIL import Image

    from library.api import routes_pdf_revisions as api

    data, doc, archive = sample
    ref, revision = _build(sample, response)
    monkeypatch.setattr(api, "_archive", lambda **_: archive)
    monkeypatch.setattr(api, "get_settings", lambda: SimpleNamespace(library_home=str(tmp_path)))
    monkeypatch.setattr(api, "MAX_PDF_BYTES", 1)  # exercise the large branch with the existing PDF
    raw = data
    reads = []

    async def source(_):
        async def stream():
            reads.append(len(raw))
            for start in range(0, len(raw), 4096):
                yield raw[start:start + 4096]

        return doc, SimpleNamespace(size_bytes=len(data), sha256=doc.sha256, stream=stream())

    monkeypatch.setattr(api, "_source", source)
    hit, = revision.find_literal(CAPTIONS[0]).hits
    result = await api.asset(doc.entry_id, ref.revision_id, hit.figure.asset_id)
    assert result.status_code == 200
    assert (await api.view(doc.entry_id, ref.revision_id))["original_verification"] == "not_checked"
    assert not reads
    async with api._large_page_lock:
        with pytest.raises(HTTPException) as busy:
            await api.original_page(doc.entry_id, ref.revision_id, 2)
        assert busy.value.status_code == 429 and busy.value.headers == {"Retry-After": "1"}
    assert not reads

    async def disconnected():
        return True

    with pytest.raises(HTTPException) as cancelled:
        await api.original_page(doc.entry_id, ref.revision_id, 2,
                                request=SimpleNamespace(is_disconnected=disconnected))
    assert cancelled.value.status_code == 499 and not api._large_page_lock.locked()
    reads.clear()
    original = await api.original_page(doc.entry_id, ref.revision_id, 2)
    assert Image.open(BytesIO(original.body)).format == "JPEG"
    assert reads == [len(data)]
    raw = data[:-1] + bytes([data[-1] ^ 1])
    assert (await api.view(doc.entry_id, ref.revision_id))["original_verification"] == "not_checked"
    with pytest.raises(HTTPException) as error:
        await api.original_page(doc.entry_id, ref.revision_id, 2)
    assert error.value.status_code == 409


@pytest.mark.parametrize("problem", ["mismatched_box", "ambiguous_layout", "wrong_markdown_order", "duplicate_caption"])
def test_uncertain_caption_is_only_page_linked(sample, response, problem):
    blocks = response["prunedResult"]["parsing_res_list"]
    if problem == "mismatched_box":
        blocks[0]["block_bbox"] = [100, 50, 499, 300]
    elif problem == "ambiguous_layout":
        blocks.append(dict(block_label="image", block_bbox=[99, 50, 500, 300], block_content=""))
    elif problem == "wrong_markdown_order":
        response["markdown"]["text"] = response["markdown"]["text"].replace(CAPTIONS[0], "Intervening text\n" + CAPTIONS[0])
    else:
        response["markdown"]["text"] += "\n\n" + CAPTIONS[0]
    _, revision = _build(sample, response)
    hits = revision.find_literal(CAPTIONS[0]).hits
    assert hits and all(h.locator.page == 2 and h.figure is None for h in hits)
    assert revision.find_literal(CAPTIONS[1]).hits[0].figure is not None
