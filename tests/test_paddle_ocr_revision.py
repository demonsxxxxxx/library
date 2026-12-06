import asyncio
import base64
import io
import json

import httpx
import pytest
from pypdf import PdfReader

from library.document_revisions.archive import sha256
from library.config import get_settings
from library.document_revisions.paddle_ocr import (
    BACKEND,
    OcrPage,
    _page,
    _request,
    candidate_pages,
    recognize_pages,
)
from library.document_revisions.pdf import build_pdf_revision
from library.document_revisions.weknora import WImage, WPage, project_pages
from test_pdf_document_revision import FIXTURES, SCAN_TEXT, frozen_export, mixed_pdf
from test_pdf_document_revision import sample as fixture_sample

ENDPOINT = "https://ocr.example.invalid/layout-parsing"
sample = fixture_sample


def test_automatic_candidates_exclude_native_and_mixed_text_pages():
    pages = (
        WPage(1, True, ("visible native text", WImage(b"jpeg", scanned=True))),
        WPage(2, False, (WImage(b"jpeg", scanned=True),)),
        # The original native-text signal survives even when projection is empty.
        WPage(3, True, ()),
        WPage(4, False, (" \t\n",)),
        # Extractable hidden text is still a native text layer.
        WPage(5, False, ("hidden native text", WImage(b"jpeg", scanned=True))),
    )
    assert candidate_pages(pages) == (2, 4)


@pytest.fixture(autouse=True)
def configured_ocr(monkeypatch):
    monkeypatch.setenv("PDF_REVISION_PADDLE_OCR_ENDPOINT", ENDPOINT)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("reply, warning", [
    ({"errorCode": 0, "result": {"dataInfo": {"numPages": 2}, "layoutParsingResults": []}},
     "paddle_ocr_page_count_mismatch"),
    ({"errorCode": 1, "errorMsg": "do not retain provider diagnostics"}, "paddle_ocr_service_rejected"),
])
async def test_response_rejection(reply, warning):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply))) as client:
        output = await _request(client, b"sample", (4,))
    assert output[4].text == "" and output[4].warnings == (warning,)


async def test_redirect_is_not_followed(monkeypatch):
    original_send = httpx.AsyncClient.send
    seen = []

    async def send(client, request, **kw):
        assert client.trust_env is False and client.follow_redirects is False
        seen.append(str(request.url))
        body = json.loads(request.content)
        with io.BytesIO(base64.b64decode(body["file"], validate=True)) as data:
            subset = PdfReader(data)
            assert len(subset.pages) == 1 and not subset.pages[0].extract_text().strip()
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(
                307, headers={"Location": "https://outside.invalid/"}))) as mock:
            return await original_send(mock, request, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    raw = mixed_pdf()
    projected = project_pages(frozen_export(raw), source_sha256=sha256(raw))
    checkpoints = []

    async def fence():
        checkpoints.append(1)

    results = await recognize_pages(raw, projected, before_send=fence)
    assert seen == [ENDPOINT] and checkpoints == [1]
    assert results[2].warnings == ("paddle_ocr_unavailable",)

    async def cancelled():
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await recognize_pages(raw, projected, before_send=cancelled)
    assert seen == [ENDPOINT]


async def test_automatic_ocr_keeps_original_physical_page_number(sample, monkeypatch):
    import library.document_revisions.paddle_ocr as paddle_ocr

    raw, document, archive = sample

    def parser(data):
        export = frozen_export(data)
        # Simulate native text omitted by the projection; page 3's original
        # has_native_text signal should prevent it from becoming an OCR candidate.
        blocks = [block for block in export.document.source_blocks if block.locator.page < 3]
        export.document.content = export.document.content[:blocks[-1].end]
        export.document.source_blocks = blocks
        return export

    requests = []

    async def fake_request(client, data, physical_pages, *, endpoint=None):
        subset = PdfReader(io.BytesIO(data))
        assert len(subset.pages) == 1
        assert not (subset.pages[0].extract_text() or "").strip()
        requests.append((physical_pages, endpoint))
        return {physical_pages[0]: OcrPage(text=SCAN_TEXT)}

    monkeypatch.setattr(paddle_ocr, "_request", fake_request)
    projected = project_pages(parser(raw), source_sha256=document.sha256)
    sent = []

    async def before_send():
        sent.append(True)

    recognized = await recognize_pages(raw, projected, before_send=before_send, endpoint=ENDPOINT)
    assert set(recognized) == {2}
    assert requests == [((2,), ENDPOINT)] and sent == [True]

    ref = build_pdf_revision(
        raw, document=document, filename="fixture-mixed.pdf", archive=archive,
        parser=parser, enabled=True, paddle_pages=recognized,
    )
    revision = archive.read(ref, allowed={ref})
    assert revision.find_literal("SCAN-VERIFY-8127").hits[0].locator.page == 2
    assert revision.find_literal("RETENTION-KEY-6304").hits[0].locator.page == 3
    assert "native_text_recovered_from_original" in revision.manifest.coverage.pages[2].warnings


def test_native_page_ocr_input_cannot_replace_projected_or_recovered_text(sample):
    raw, document, archive = sample

    def parser(data):
        export = frozen_export(data)
        blocks = [block for block in export.document.source_blocks if block.locator.page < 3]
        export.document.content = export.document.content[:blocks[-1].end]
        export.document.source_blocks = blocks
        return export

    ref = build_pdf_revision(
        raw, document=document, filename="fixture-mixed.pdf", archive=archive,
        parser=parser, enabled=True,
        paddle_pages={1: OcrPage(text="INCIDENTAL OCR MUST NOT REPLACE NATIVE TEXT"),
                      3: OcrPage(text="INCIDENTAL OCR MUST NOT REPLACE RECOVERED TEXT")},
    )
    revision = archive.read(ref, allowed={ref})
    assert revision.find_literal("LEFT-ORDER-7419").hits[0].locator.page == 1
    assert revision.find_literal("RETENTION-KEY-6304").hits[0].locator.page == 3
    assert "INCIDENTAL OCR" not in revision.content
    assert revision.manifest.coverage.pages[0].engine == "text_layer"
    assert "native_text_recovered_from_original" in revision.manifest.coverage.pages[2].warnings


def test_ocr_archive_keeps_table_layout_and_review_state(sample):
    data, document, archive = sample
    table = "<table><tr><th rowspan='2'>Field</th><th>Value</th></tr><tr><td>−0.5</td></tr></table>"
    img = base64.b64encode((FIXTURES / "source_p1_img1.jpg").read_bytes()).decode()
    recognized = _page({"markdown": {"text": SCAN_TEXT + "\n" + table + "\n![figure](fig.jpg)",
                        "images": {"fig.jpg": img, "unused.jpg": "https://outside.invalid/not-fetched"}},
                        "prunedResult": {"width": 600, "height": 800, "parsing_res_list": [
                            {"block_label": "table", "block_content": table, "block_bbox": [60, 80, 540, 720]},
                        ]}}, 2)
    ref = build_pdf_revision(data, document=document, filename="fixture-mixed.pdf", archive=archive,
                             parser=frozen_export, enabled=True, paddle_pages={2: recognized})
    revision = archive.read(ref, allowed={ref})
    assert revision.manifest.parser.ocr_backend == BACKEND
    assert revision.manifest.coverage.pages[1].status == "partial"
    assert "paddle_ocr_image_unavailable" in revision.manifest.coverage.pages[1].warnings
    assert revision.find_literal("SCAN-VERIFY-8127").hits[0].locator.page == 2
    assert "![figure]" not in revision.content
    assert revision.layout.pages[1].regions[0].bbox == (0.1, 0.1, 0.9, 0.9)
    grid = revision.tables[0].grid
    assert grid.cells[0].rowspan == 2 and grid.cells[-1].text == "−0.5"
    assert revision.tables[0].locator.page == 2
    assert len([x for x in revision.source_map if x.kind == "image" and x.locator.page == 2]) == 2


async def test_viewer_recognize_uses_internal_ocr_when_enabled(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from library.api import routes_pdf_revisions as api
    from library.config import Settings
    from library.document_revisions.models import DocumentRef

    raw = mixed_pdf()
    doc = DocumentRef(entry_id="e", file_id="f", sha256=sha256(raw))

    async def source(_):
        async def stream():
            yield raw
        return doc, SimpleNamespace(size_bytes=len(raw), sha256=doc.sha256, display_name="test.pdf", stream=stream())

    async def recognize(data, pages, *, before_send):
        assert data == raw
        assert len(pages) == 3
        await before_send()
        return {2: _page({"markdown": {"text": SCAN_TEXT}}, 2)}

    monkeypatch.setattr(api, "get_settings", lambda: Settings(
        _env_file=None, library_home=str(tmp_path), pdf_revision_viewer_enabled=True,
        pdf_revision_paddle_ocr_enabled=True, pdf_revision_weknora_python="fixture", pdf_revision_weknora_source="fixture",
    ))
    monkeypatch.setattr(api, "_source", source)
    monkeypatch.setattr(api, "recognize_pages", recognize)
    monkeypatch.setattr(api, "WeKnoraBuiltin", lambda *_: frozen_export)
    monkeypatch.setattr(api, "get_chat_client", lambda *_: pytest.fail("no vision calls in internal OCR mode"))
    result = await api.recognize("e", api.BuildOptions(allow_vision=True))
    view = await api.view("e", result["revision_id"])
    assert view["coverage"].pages[1].engine == "paddle_ocr"
    assert any(s["kind"] == "ocr" and s["page"] == 2 and SCAN_TEXT in s["text"] for s in view["segments"])
