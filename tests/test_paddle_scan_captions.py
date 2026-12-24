"""Physical-page evidence for rotated captions and grouped scanned records."""

import base64
import os
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, NameObject

from library.document_revisions import pdf as revision_pdf
from library.document_revisions.archive import _validate_projection
from library.document_revisions.paddle_ocr import OcrPage, candidate_pages
from library.document_revisions.weknora import (
    WImage,
    WPage,
    WeKnoraBuiltin,
    project_pages,
    recover_native_pages,
)
from test_pdf_document_revision import FIXTURES, frozen_export, mixed_pdf
from test_pdf_document_revision import sample as fixture_sample
from test_pdf_figure_links import _build, response as fixture_response

sample = fixture_sample
response = fixture_response


def _center(text):
    return f'<div style="text-align: center;">{text}</div>'


def _block(kind, box, text=""):
    return dict(block_label=kind, block_bbox=box, block_content=text)


def _response(lines, blocks, images=None):
    return {
        "prunedResult": {"width": 1000, "height": 1000, "parsing_res_list": blocks},
        "markdown": {"text": "\n\n".join(lines), "images": images or {}},
    }


def _photo(label="图一：Side view", *, left=False):
    box = [250, 100, 650, 700]
    key = "imgs/img_in_image_box_250_100_650_700.jpg"
    img = base64.b64encode((FIXTURES / "source_p1_img1.jpg").read_bytes()).decode()
    title = [232, 200, 252, 600] if left else [648, 200, 668, 600]
    return _response(
        [_center("Album"), _center(f'<img src="{key}" />'), _center(label)],
        [_block("image", box), _block("figure_title", title, label)],
        {key: img},
    )


@pytest.mark.parametrize("left,label", [(True, "Fig. 2: Left"), (False, "图十二区域")])
def test_side_caption_and_image_survive_archive(sample, left, label):
    archive = sample[2]
    ref, revision = _build(sample, _photo(label, left=left))
    assert _center("Album") in revision.content
    (hit,) = revision.find_literal(label).hits
    assert archive.read_hit(ref, hit, allowed={ref}) == hit
    assert hit.figure.locator.bbox == (0.25, 0.1, 0.65, 0.7)
    assert hit.figure.locator.page == hit.locator.page == 2
    assert (
        archive.read_asset(ref, hit.figure.asset_id, allowed={ref})
        == (FIXTURES / "source_p1_img1.jpg").read_bytes()
    )
    preview = archive.read_pdf_page(ref, 2, allowed={ref})
    assert any(item.get("text") == label for item in preview["segments"])


@pytest.mark.parametrize(
    "problem", ["gutter", "heading", "duplicate", "missing_crop", "intervening", "overlap"]
)
def test_side_caption_needs_geometry_and_transcript(sample, problem):
    label = "Album section" if problem == "heading" else "图一：Side view"
    data = _photo(label)
    md, blocks = data["markdown"], data["prunedResult"]["parsing_res_list"]
    if problem == "gutter":
        blocks.append(_block("image", [670, 100, 995, 700]))
    elif problem == "duplicate":
        md["text"] += "\n" + label
    elif problem == "missing_crop":
        md["images"].clear()
    elif problem == "intervening":
        md["text"] = md["text"].replace(_center(label), "Unrelated\n" + _center(label))
    elif problem == "overlap":
        blocks[1]["block_bbox"] = [610, 200, 668, 600]
    _, revision = _build(sample, data)
    hits = revision.find_literal(label).hits
    assert hits and all(h.locator.page == 2 and h.figure is None for h in hits)


GROUP_LABEL = "图七：Grouped records"


def _group():
    tables = [f"<table><tr><td>{x}</td></tr></table>" for x in ("North", "South")]
    return _response(
        [*tables, _center(GROUP_LABEL)],
        [
            _block("table", [200, 70, 750, 390], tables[0]),
            _block("table", [200, 560, 750, 920], tables[1]),
            _block("figure_title", [770, 320, 790, 680], GROUP_LABEL),
        ],
    )


def test_scan_uses_whole_group_not_one_table(sample):
    archive = sample[2]
    ref, revision = _build(sample, _group())
    (hit,) = revision.find_literal(GROUP_LABEL).hits
    assert len(revision.tables) == 2
    assert hit.figure.locator.bbox == (0.2, 0.07, 0.75, 0.92)
    assert hit.locator.page == hit.figure.locator.page == 2
    assert archive.read_hit(ref, hit, allowed={ref}) == hit
    with Image.open(BytesIO(archive.read_asset(ref, hit.figure.asset_id, allowed={ref}))) as crop:
        with Image.open(FIXTURES / "source_page_2.jpg") as scan:
            assert crop.size == (
                round(scan.width * 0.75) - round(scan.width * 0.2),
                round(scan.height * 0.92) - round(scan.height * 0.07),
            )
    rows = tuple(
        row.model_copy(
            update={"locator": row.locator.model_copy(update={"bbox": (0.2, 0.07, 0.75, 0.39)})}
        )
        if row.source_map_id == hit.figure.source_map_id
        else row
        for row in revision.source_map
    )
    with pytest.raises(ValueError, match="caption-to-figure"):
        _validate_projection(replace(revision, source_map=rows))


@pytest.mark.parametrize(
    "problem", ["competing", "one_column", "gap", "inline", "stray_grid", "two_captions", "no_box"]
)
def test_group_ambiguity_keeps_page_reference(sample, problem):
    data = _group()
    md, blocks = data["markdown"], data["prunedResult"]["parsing_res_list"]
    if problem == "competing":
        blocks.append(_block("chart", [32, 50, 80, 400]))
    elif problem == "one_column":
        blocks[2]["block_bbox"] = [770, 100, 790, 300]
    elif problem == "gap":
        md["text"] = md["text"].replace(_center(GROUP_LABEL), "Unrelated\n" + GROUP_LABEL)
    elif problem == "inline":
        md["text"] = md["text"].replace("\n\n" + _center(GROUP_LABEL), GROUP_LABEL)
    elif problem == "stray_grid":
        blocks.append(_block("table", [10, 80, 30, 300], blocks[0]["block_content"]))
    elif problem == "two_captions":
        blocks.append(_block("figure_title", [10, 80, 30, 300], "Fig. 2: another"))
    else:
        blocks[1]["block_bbox"] = None
    _, revision = _build(sample, data)
    (hit,) = revision.find_literal(GROUP_LABEL).hits
    assert hit.figure is None and hit.locator.page == 2


@pytest.mark.parametrize(
    "text,selected",
    [
        ("2", True),
        ("Page 2 of 3", True),
        ("第 2 页", True),
        ("2025", False),
        ("2 kg", False),
        ("目录", False),
        ("3", False),
    ],
)
def test_scanned_folio_is_not_a_transcript(text, selected):
    scan = WImage(b"", scanned=True)
    expected = (2,) if selected else ()
    assert candidate_pages([WPage(2, True, (text, scan))], recovered={}) == expected
    assert candidate_pages([WPage(2, True, (scan,))], recovered={2: text}) == expected
    assert candidate_pages([WPage(2, True, (text, WImage(b"", scanned=False)))], recovered={}) == ()


def test_folio_does_not_mask_failed_scan(sample, monkeypatch):
    pdf, document, archive = sample
    pages = list(project_pages(frozen_export(pdf), source_sha256=document.sha256))
    pages[1] = replace(pages[1], has_native_text=True, parts=(*pages[1].parts, "2"))
    monkeypatch.setattr(revision_pdf, "project_pages", lambda *a, **kw: tuple(pages))
    ref = revision_pdf.build_pdf_revision(
        pdf,
        document=document,
        filename="mixed.pdf",
        archive=archive,
        parser=frozen_export,
        enabled=True,
        paddle_pages={2: OcrPage(warnings=("paddle_ocr_timeout",))},
    )
    state = archive.read(ref, allowed={ref}).manifest.coverage.pages[1]
    assert state.status == "failed" and "paddle_ocr_timeout" in state.warnings


def test_legacy_archive_does_not_reinterpret_figure_titles(sample, response):
    _, revision = _build(sample, response)
    layout = revision.layout.model_copy(deep=True)
    layout.versions.pop("figure_projection")
    regions = layout.pages[1].regions
    regions.append(regions[1].model_copy(update={"kind": "figure_title", "text": "Fig. 1 extra"}))
    _validate_projection(replace(revision, layout=layout))


def test_shard_folio_uses_original_number():
    scan = WImage(b"", scanned=True)
    pages = [WPage(2, True, (scan,))]
    assert candidate_pages(pages, recovered={2: "10"}, page_offset=8) == (2,)
    assert candidate_pages(pages, recovered={2: "2"}, page_offset=8) == ()


def test_live_docreader_recovers_only_a_folio_on_scan():
    python = os.getenv("LIBRARY_TEST_WEKNORA_PYTHON")
    checkout = os.getenv("LIBRARY_TEST_WEKNORA_SOURCE")
    if not python and not checkout:
        pytest.skip("set both LIBRARY_TEST_WEKNORA_PYTHON and LIBRARY_TEST_WEKNORA_SOURCE")
    assert python and checkout
    writer = PdfWriter(BytesIO(mixed_pdf()))
    page = writer.pages[1]
    extra = DecodedStreamObject()
    extra.set_data(b"BT /F1 10 Tf 32 12 Td (2) Tj ET")
    page[NameObject("/Contents")] = ArrayObject(
        [page.raw_get("/Contents"), writer._add_object(extra)]
    )
    buf = BytesIO()
    writer.write(buf)
    pdf = buf.getvalue()
    export = WeKnoraBuiltin(Path(python), Path(checkout))(pdf)
    pages = project_pages(export, source_sha256=export.source_sha256)
    recovered = recover_native_pages(pdf, pages)
    assert recovered == {2: "2"}
    assert candidate_pages(pages, recovered=recovered) == (2,)
