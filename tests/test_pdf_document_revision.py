"""Exercise the local revision path without a Library instance or a provider key."""

import base64
import json
import os
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageChops, ImageStat
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, EncodedStreamObject, NameObject, NumberObject

from library.document_revisions import pdf as revision_pdf
from library.document_revisions.archive import RevisionArchive, _archive_path, sha256
from library.document_revisions.models import DocumentRef
from library.document_revisions.pdf import VisionReply, VisionRequest, build_pdf_revision
from library.document_revisions.weknora import WEKNORA_COMMIT, WeKnoraBuiltin, WExport, project_pages

FIXTURES = Path(__file__).with_name("fixtures") / "pdf_revision"
TRUTH = {
    "LEFT-ORDER-7419": 1,
    "RIGHT-ORDER-8102": 1,
    "Figure 1. Sensor response over time.": 1,
    "GRID-REF-5281": 1,
    "SCAN-VERIFY-8127": 2,
    "RETENTION-KEY-6304": 3,
}
SCAN_TEXT = (
    "Calibration archive - scanned leaf\n\n"
    "Tracking identifier: SCAN-VERIFY-8127\n\n"
    "Witness observation: 13 reference units.\n\n"
    "End of the scanned record."
)
LATE_KEY = "RETENTION-KEY-6304"


@lru_cache(maxsize=1)
def mixed_pdf() -> bytes:
    """Construct a synthetic mixed document without committing a raw PDF."""
    writer = PdfWriter()
    name = NameObject
    font = writer._add_object(DictionaryObject({name("/Type"): name("/Font"),
        name("/Subtype"): name("/Type1"), name("/BaseFont"): name("/Helvetica")}))
    for n, lines in enumerate((
        [(48, 740, "Mixed format calibration report"), (48, 680, "Left column sequence:"),
         (310, 680, "Right column sequence:"), (48, 655, "LEFT-ORDER-7419 appears first."),
         (310, 655, "RIGHT-ORDER-8102 appears second."), (48, 320, "Figure 1. Sensor response over time."),
         (48, 230, "Table 1. Reference measurements"), (48, 200, "North GRID-REF-5281 19.625"),
         (48, 180, "South GRID-REF-3174 22.125")],
        [],
        [(48, 740, "Independent closeout for the calibration"),
         (48, 700, "RETENTION-KEY-6304 remains in the closeout.")],
    )):
        page = writer.add_blank_page(612, 792)
        resources = DictionaryObject({name("/Font"): DictionaryObject({name("/F1"): font})})
        commands = [f"BT /F1 12 Tf {x} {y} Td ({text}) Tj ET" for x, y, text in lines]
        if n in (0, 1):
            image_path = FIXTURES / ("source_p1_img1.jpg" if n == 0 else "source_page_2.jpg")
            with Image.open(image_path) as image:
                width, height = image.size
            xobj = EncodedStreamObject()
            xobj._data = image_path.read_bytes()
            xobj.update({name("/Type"): name("/XObject"), name("/Subtype"): name("/Image"),
                         name("/Width"): NumberObject(width), name("/Height"): NumberObject(height),
                         name("/BitsPerComponent"): NumberObject(8), name("/ColorSpace"): name("/DeviceRGB"),
                         name("/Filter"): name("/DCTDecode")})
            resources[name("/XObject")] = DictionaryObject({name("/Im"): writer._add_object(xobj)})
            commands.append("q 210 0 0 100 48 350 cm /Im Do Q" if n == 0 else "q 612 0 0 792 0 0 cm /Im Do Q")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(commands).encode("ascii"))
        page[name("/Contents")] = writer._add_object(stream)
        page[name("/Resources")] = resources
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def frozen_export(pdf: bytes) -> WExport:
    value = json.loads((FIXTURES / "weknora.json").read_bytes())
    images = value["document"]["images"]
    for key, name in images.items():
        images[key] = base64.b64encode((FIXTURES / name).read_bytes()).decode("ascii")
    assert pdf == mixed_pdf()
    value["source_sha256"] = sha256(pdf)
    return WExport.model_validate(value)


@pytest.fixture
def sample(tmp_path):
    pdf = mixed_pdf()
    document = DocumentRef(file_id="test-file", entry_id="test-entry", sha256=sha256(pdf))
    archive = RevisionArchive(tmp_path)
    return pdf, document, archive


def build(sample, **overrides):
    pdf, document, archive = sample
    options = {
        "enabled": True,
        "parser": frozen_export,
        "permit_vision": lambda *_: True,
        "vision": lambda _: VisionReply(status="complete", markdown=SCAN_TEXT),
    }
    options.update(overrides)
    return build_pdf_revision(pdf, document=document, filename="fixture-mixed.pdf", archive=archive, **options)


def _check_round_trip(sample, parser):
    pdf, document, archive = sample
    requested: list[VisionRequest] = []
    authorized = []

    def allow(source, model, page):
        authorized.append((source, model, page))
        return source == document

    def vision(request):
        requested.append(request)
        return VisionReply(status="complete", markdown=SCAN_TEXT)

    ref = build(sample, parser=parser, permit_vision=allow, vision=vision)
    result = archive.read(ref, allowed={ref})
    assert authorized == [(document, "deepseek-v4-flash", 2)]
    assert [x.page for x in requested] == [2]
    assert result.manifest.source_version.size_bytes == len(pdf)
    assert result.manifest.parser.version == WEKNORA_COMMIT
    assert result.manifest.parser.route == "mixed"
    assert result.manifest.status == "partial"
    assert [(p.engine, p.status) for p in result.manifest.coverage.pages] == [
        ("text_layer", "partial"), ("vision", "parsed"), ("text_layer", "partial"),
    ]
    assert "native_layout_not_verified" in result.manifest.coverage.pages[0].warnings
    assert result.manifest.coverage.failed == ()
    assert all(result.content.count(line) == 1 for line in SCAN_TEXT.splitlines() if line)

    with pdfium.PdfDocument(pdf) as original:
        assert len(original) == 3
        native = []
        reference = []
        for page in original:
            text_page = page.get_textpage()
            native.append(text_page.get_text_bounded())
            text_page.close()
            bitmap = page.render(scale=1)
            reference.append(bitmap.to_pil().convert("L").resize((80, 100)))
            bitmap.close()
            page.close()
    assert not native[1].strip()
    with Image.open(BytesIO(requested[0].jpeg)) as jpg:
        image = jpg.convert("L").resize((80, 100))
    errors = [ImageStat.Stat(ImageChops.difference(image, other)).mean[0] for other in reference]
    assert errors[1] < 5 and errors[1] < min(errors[0], errors[2])

    hits = {}
    for phrase, expected_page in TRUTH.items():
        search = result.find_literal(phrase)
        assert search.coverage == result.manifest.coverage
        hit, = search.hits
        assert hit.locator.page == expected_page
        assert hit.locator.bbox is None
        assert hit.quote == phrase
        start, end = hit.content_range
        assert result.content[start:end] == phrase
        assert archive.read_hit(ref, hit, allowed={ref}) == hit
        if expected_page != 2:
            assert [n for n, text in enumerate(native, 1) if phrase in text] == [expected_page]
        hits[phrase] = hit
    image_id, = hits["SCAN-VERIFY-8127"].asset_ids
    assert archive.read_asset(ref, image_id, allowed={ref}) == requested[0].jpeg
    assert f"kb-asset://{image_id}" in result.content
    return ref, hits


def test_frozen_pdf_lands_six_mapped_hits(sample):
    _check_round_trip(sample, frozen_export)


def test_missing_exported_text_is_recovered_from_its_original_physical_page(sample):
    pdf, _, archive = sample
    def parser(data):
        export = frozen_export(data)
        # Drop the final text page's mapped output but retain its native-layer signal.
        blocks = [b for b in export.document.source_blocks if b.locator.page < 3]
        export.document.content = export.document.content[:blocks[-1].end]
        export.document.source_blocks = blocks
        return export
    ref = build(sample, parser=parser, vision=None)
    rev = archive.read(ref, allowed={ref})
    hit, = rev.find_literal(LATE_KEY).hits
    assert hit.locator.page == 3
    p = rev.manifest.coverage.pages[2]
    assert p.status == "partial" and "native_text_recovered_from_original" in p.warnings
    assert rev.manifest.coverage.failed == (2,)  # genuinely scanned page was not invented


def test_live_pinned_docreader_on_same_fixture(sample):
    # Offline optional integration: no installation, remote calls, or ambient settings.
    python = os.getenv("LIBRARY_TEST_WEKNORA_PYTHON")
    source = os.getenv("LIBRARY_TEST_WEKNORA_SOURCE")
    if not python and not source:
        pytest.skip("set both LIBRARY_TEST_WEKNORA_PYTHON and LIBRARY_TEST_WEKNORA_SOURCE")
    assert python and source, "both W integration settings are required"
    _check_round_trip(sample, WeKnoraBuiltin(Path(python), Path(source)))


@pytest.mark.parametrize("total", [200, 201])
def test_weknora_projection_page_limit(sample, total):
    pdf, document, _ = sample
    export = frozen_export(pdf)
    extra = total - 3
    export.has_native_text[-1:-1] = [False] * extra
    export.document.metadata.page_count = total
    export.document.metadata.text_page_count += extra
    export.document.source_blocks[-1].locator.page = total
    if total == 201:
        with pytest.raises(ValueError, match="page count"):
            project_pages(export, source_sha256=document.sha256)
    else:
        pages = project_pages(export, source_sha256=document.sha256)
        assert len(pages) == total
        assert LATE_KEY in " ".join(pages[-1].parts)


def test_live_pinned_docreader_200_page_limit(tmp_path):
    python = os.getenv("LIBRARY_TEST_WEKNORA_PYTHON")
    source = os.getenv("LIBRARY_TEST_WEKNORA_SOURCE")
    if not python and not source:
        pytest.skip("set both LIBRARY_TEST_WEKNORA_PYTHON and LIBRARY_TEST_WEKNORA_SOURCE")
    assert python and source, "both W integration settings are required"
    parser = WeKnoraBuiltin(Path(python), Path(source))
    fixture = PdfReader(BytesIO(mixed_pdf()))
    writer = PdfWriter()
    for _ in range(199):
        writer.add_page(fixture.pages[2])
    writer.add_page(fixture.pages[0])
    output = BytesIO()
    writer.write(output)
    pdf = output.getvalue()
    document = DocumentRef(file_id="test-file", entry_id="test-entry", sha256=sha256(pdf))
    archive = RevisionArchive(tmp_path)
    ref = build_pdf_revision(pdf, document=document, filename="long.pdf", archive=archive,
                             parser=parser, enabled=True)
    revision = archive.read(ref, allowed={ref})
    assert revision.manifest.coverage.total == 200
    hit, = revision.find_literal("GRID-REF-5281").hits
    assert hit.locator.page == 200

    writer.add_page(fixture.pages[2])
    over = BytesIO()
    writer.write(over)
    with pytest.raises(ValueError, match="page limit"):
        parser(over.getvalue())


def test_disabled_and_mismatched_original_do_not_read_parser(sample, tmp_path):
    def forbidden(_):
        pytest.fail("parser called before enable/identity check")

    with pytest.raises(RuntimeError, match="disabled"):
        build(sample, enabled=False, parser=forbidden)
    pdf, document, archive = sample
    with pytest.raises(ValueError, match="specified original"):
        build((pdf + b"x", document, archive), parser=forbidden)
    assert list(tmp_path.iterdir()) == []


def test_new_revision_keeps_old_ranges_and_scopes(sample):
    _, document, archive = sample
    first = build(sample)
    v1 = archive.read(first, allowed={first})
    hit1, = v1.find_literal(LATE_KEY).hits
    # Deliberately alter Markdown presentation (including non-BMP text) to prove
    # Unicode offsets belong to the archived revision, not the original bytes.
    prefix = "<!-- 校验 🧪 -->\n\n"
    second = build(sample, vision=lambda _: VisionReply(status="complete", markdown=prefix + SCAN_TEXT))
    v2 = archive.read(second, allowed={second})
    hit2, = v2.find_literal(LATE_KEY).hits
    assert first != second and first.document == second.document
    assert hit1.locator.page == hit2.locator.page == 3
    assert hit2.content_range == tuple(n + len(prefix) for n in hit1.content_range)
    assert archive.read_hit(first, hit1, allowed={first, second}) == hit1
    assert archive.read(first, allowed={first, second}) == v1
    with pytest.raises(ValueError, match="different revision"):
        archive.read_hit(second, hit1, allowed={first, second})
    with pytest.raises(ValueError, match="does not match"):
        archive.read_hit(first, hit1.model_copy(update={"quote": "not the quote"}), allowed={first})

    for wrong_document in (
        document.model_copy(update={"entry_id": "another-entry"}),
        document.model_copy(update={"sha256": "0" * 64}),
    ):
        wrong_ref = first.model_copy(update={"document": wrong_document})
        with pytest.raises(ValueError, match="requested revision and original"):
            archive.read(wrong_ref, allowed={wrong_ref})
    for ref in (first, first.model_copy(update={"revision_id": uuid4()})):
        with pytest.raises(PermissionError):
            archive.read(ref, allowed={second})
    with pytest.raises(PermissionError):
        archive.read_hit(first, hit1, allowed={second})
    with pytest.raises(PermissionError):
        archive.read_asset(first, v1.manifest.assets[0].asset_id, allowed={second})


@pytest.mark.parametrize(("mode", "warning"), [
    ("no_policy", "vision_not_authorized"),
    ("denied", "vision_not_authorized"),
    ("policy_error", "vision_policy_error"),
    ("no_client", "vision_client_unconfigured"),
    ("missing_image", "scan_image_missing_or_invalid"),
    ("ambiguous_scan", "scan_has_native_layer_needs_review"),
    ("timeout", "vision_timeout"),
    ("failed_reply", "vision_failed"),
    ("request_error", "vision_request_failed"),
    ("truncated", "vision_truncated"),
    ("unreadable", "vision_unreadable"),
    ("empty", "vision_empty_response"),
    ("reserved_uri", "vision_reserved_asset_uri"),
])
def test_failed_page_is_not_reported_as_no_match(sample, mode, warning):
    _, document, archive = sample
    calls = []

    def parser(pdf):
        value = frozen_export(pdf)
        if mode == "missing_image":
            del value.document.images["images/source_page_2.jpg"]
        if mode == "ambiguous_scan":
            value.has_native_text[1] = True
        return value

    def policy(*_):
        if mode == "policy_error":
            raise RuntimeError("policy unavailable")
        return mode != "denied"

    def vision(request):
        calls.append(request.page)
        if mode == "timeout":
            raise TimeoutError
        if mode == "request_error":
            raise OSError
        if mode == "empty":
            return VisionReply(status="complete", markdown="\n ")
        if mode == "reserved_uri":
            return VisionReply(status="complete", markdown=SCAN_TEXT + "\n![Image](kb-asset://unmapped)")
        return VisionReply(status="failed" if mode == "failed_reply" else mode, markdown=SCAN_TEXT)

    ref = build(sample, parser=parser, permit_vision=None if mode == "no_policy" else policy,
                vision=None if mode == "no_client" else vision)
    archived = archive.read(ref, allowed={ref})
    assert archived.manifest.status == "partial"
    search = archived.find_literal("SCAN-VERIFY-8127")
    assert search.hits == ()
    assert search.coverage.failed == (2,)
    assert search.coverage.pages[1].warnings == (warning,)
    assert archived.find_literal(LATE_KEY).hits[0].locator.page == 3
    requested_modes = {"timeout", "failed_reply", "request_error", "truncated", "unreadable", "empty", "reserved_uri"}
    assert calls == ([2] if mode in requested_modes else [])


def test_duplicate_image_bytes_share_one_asset(sample):
    _, document, archive = sample

    def parser(pdf):
        value = frozen_export(pdf)
        images = value.document.images
        images["images/source_p1_img1.jpg"] = images["images/source_p1_fig1.jpg"]
        return value

    ref = build(sample, parser=parser)
    result = archive.read(ref, allowed={ref})
    one, two = [r for r in result.source_map if r.locator.page == 1 and r.kind == "image"]
    assert one.asset_ids == two.asset_ids
    assert len(result.manifest.assets) == result.manifest.coverage.image_count == 2


def test_same_page_overlap_downgrades_only_the_conflicting_page(sample):
    pdf, document, archive = sample
    # v0.9.3 already emits overlapping spans for the two columns of page 1.
    # Construct a disjoint control, preserving the same per-page character union.
    def disjoint(data):
        export = frozen_export(data)
        blocks = export.document.source_blocks
        for left, right in zip(blocks, blocks[1:]):
            if left.end > right.start:
                assert left.locator.page == right.locator.page
                assert left.start < right.start < left.end <= right.end
                left.end = right.start
        return export

    clean = project_pages(disjoint(pdf), source_sha256=document.sha256)
    assert not any(p.source_locator_overlap for p in clean)
    baseline = build(sample, parser=disjoint)
    before = archive.read(baseline, allowed={baseline})

    def parser(data):
        export = disjoint(data)
        first = export.document.source_blocks[0]
        # Include a nested span: the next page must not inherit a shortened end.
        export.document.source_blocks.insert(1, first.model_copy(update={
            "start": first.start + 1, "end": first.start + 3,
        }))
        return export

    pages = project_pages(parser(pdf), source_sha256=document.sha256)
    assert [p.source_locator_overlap for p in pages] == [True, False, False]
    real = project_pages(frozen_export(pdf), source_sha256=document.sha256)
    assert [p.source_locator_overlap for p in real] == [True, False, False]
    assert [p.parts for p in real] == [p.parts for p in clean]
    ref = build(sample, parser=parser)
    archived = archive.read(ref, allowed={ref})
    assert archived.content == before.content
    assert archived.manifest.content_sha256 == before.manifest.content_sha256
    assert archived.manifest.parser.config_digest != before.manifest.parser.config_digest
    assert archived.manifest.coverage.pages[1:] == before.manifest.coverage.pages[1:]
    assert "docreader_source_locator_overlap_page_only" in archived.manifest.coverage.pages[0].warnings
    for phrase, page in TRUTH.items():
        hit, = archived.find_literal(phrase).hits
        assert hit.locator.page == page


@pytest.mark.parametrize(("defect", "message"), [
    ("cross_page_overlap", "docreader source locator"),
    ("reverse_page", "docreader source locator"),
    ("reverse_start", "docreader source locator"),
    ("unmapped_text", "not covered by a source locator"),
])
def test_page_overlap_does_not_hide_other_invalid_source_maps(sample, defect, message):
    pdf, document, _ = sample
    export = frozen_export(pdf)
    blocks = export.document.source_blocks
    first = blocks[0]
    blocks.insert(1, first.model_copy(update={"start": first.start + 1, "end": first.start + 3}))
    later = next(b for b in blocks if b.locator.page == 2)
    if defect == "cross_page_overlap":
        later.start = next(b.end for b in reversed(blocks) if b.locator.page == 1) - 1
    elif defect == "reverse_page":
        blocks[-1].locator.page = 1
    elif defect == "reverse_start":
        blocks.insert(2, first.model_copy())
    else:
        blocks[-1].end -= 5
    with pytest.raises(ValueError, match=message):
        project_pages(export, source_sha256=document.sha256)


def test_invalid_source_map_is_not_published(sample, tmp_path):
    def parser(pdf):
        value = frozen_export(pdf)
        value.document.source_blocks[0].end = len(value.document.content) + 1
        return value

    with pytest.raises(ValueError, match="docreader source locator"):
        build(sample, parser=parser, vision=lambda _: pytest.fail("invalid map reached vision"))
    assert list(tmp_path.iterdir()) == []


def test_unanchored_embedded_image_does_not_drop_located_pdf_text(sample):
    _, _, archive = sample
    baseline = build(sample)
    before = archive.read(baseline, allowed={baseline})

    def parser(pdf):
        export = frozen_export(pdf)
        doc = export.document
        # Real DocReader failure shape: the metadata and bytes contain an
        # extra text-layer image, but no mapped range references that image.
        orphan = "images/source_p3_img99.jpg"
        doc.images[orphan] = doc.images["images/source_page_2.jpg"]
        doc.metadata.image_source_types[orphan] = "pdf_text_layer"
        return export

    ref = build(sample, parser=parser)
    result = archive.read(ref, allowed={ref})
    assert result.content == before.content
    assert result.manifest.assets == before.manifest.assets
    assert result.manifest.parser.config_digest != before.manifest.parser.config_digest
    assert all("docreader_document_has_unanchored_images" in p.warnings
               for p in result.manifest.coverage.pages)
    for phrase, page in TRUTH.items():
        hit, = result.find_literal(phrase).hits
        assert hit.locator.page == page


@pytest.mark.parametrize("defect", ["unanchored_scan", "unbalanced_scan_totals", "untagged_image"])
def test_unanchored_embedded_image_does_not_hide_invalid_scan_metadata(sample, defect):
    pdf, document, _ = sample
    export = frozen_export(pdf)
    doc = export.document
    orphan = "images/source_page_3.jpg"
    doc.images[orphan] = doc.images["images/source_page_2.jpg"]
    if defect != "untagged_image":
        doc.metadata.image_source_types[orphan] = "scanned_pdf" if defect == "unanchored_scan" else "pdf_text_layer"
    if defect == "unbalanced_scan_totals":
        doc.metadata.scanned_page_count += 1
        doc.metadata.text_page_count -= 1
    with pytest.raises(ValueError, match="image anchors disagree|untagged image"):
        project_pages(export, source_sha256=document.sha256)


def test_interrupted_publish_never_exposes_new_revision(sample, tmp_path, monkeypatch):
    _, document, archive = sample
    previous = build(sample)
    original = archive.read(previous, allowed={previous})
    next_id = uuid4()
    monkeypatch.setattr(revision_pdf, "uuid4", lambda: next_id)

    def interrupted(stage, dest):
        assert stage.parent.name.startswith(".stage-")
        assert (stage / "manifest.json").is_file()
        next_ref = previous.model_copy(update={"revision_id": next_id})
        with pytest.raises(FileNotFoundError):
            archive.read(next_ref, allowed={next_ref})
        assert not dest.exists()
        raise OSError("simulated publish interruption")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupted)
        with pytest.raises(OSError, match="simulated publish interruption"):
            build(sample)
    assert [p.name for p in (tmp_path / "document-revisions").iterdir()] == [str(previous.revision_id)]
    assert archive.read(previous, allowed={previous}) == original
    assert build(sample).revision_id == next_id


def test_windows_transient_publish_lock_retries_rename_only(sample, monkeypatch):
    real_rename = Path.rename
    attempts = []

    def rename(stage, dest):
        attempts.append((stage, dest))
        if len(attempts) == 1:
            error = PermissionError("transient lock")
            error.winerror = 5
            raise error
        return real_rename(stage, dest)

    monkeypatch.setattr(Path, "rename", rename)
    ref = build(sample)
    # The injected lock costs one attempt; Windows may transiently lock the real rename too.
    assert 2 <= len(attempts) <= 4 and len(set(attempts)) == 1
    assert sample[2].read(ref, allowed={ref}).manifest.ref == ref


def test_existing_revision_is_not_replaced(sample, monkeypatch):
    _, document, archive = sample
    original_ref = build(sample)
    original = archive.read(original_ref, allowed={original_ref})
    monkeypatch.setattr(revision_pdf, "uuid4", lambda: original_ref.revision_id)
    with pytest.raises(FileExistsError):
        build(sample, vision=lambda _: VisionReply(status="unreadable"))
    assert archive.read(original_ref, allowed={original_ref}) == original


def test_nested_archive_paths_round_trip(sample, tmp_path):
    pdf, document, _ = sample
    nested = tmp_path / ("nested-" * 14)
    archive = RevisionArchive(nested)
    ref = build((pdf, document, archive))
    archived = archive.read(ref, allowed={ref})
    asset = archived.manifest.assets[0]
    assert sha256(archive.read_asset(ref, asset.asset_id, allowed={ref})) == asset.asset_id


def test_archive_checksums_reject_altered_content_and_asset(sample, tmp_path):
    _, document, archive = sample
    ref = build(sample)
    result = archive.read(ref, allowed={ref})
    location = _archive_path(tmp_path / "document-revisions" / str(ref.revision_id))
    hit, = result.find_literal("SCAN-VERIFY-8127").hits
    asset_id, = hit.asset_ids
    asset = location / "assets" / f"{asset_id}.jpg"
    data = asset.read_bytes()
    asset.write_bytes(bytes([data[0] ^ 1]) + data[1:])  # Same length, different SHA-256.
    with pytest.raises(ValueError, match="asset checksum"):
        archive.read_hit(ref, hit, allowed={ref})
    with pytest.raises(ValueError, match="asset checksum"):
        archive.read(ref, allowed={ref})
    with pytest.raises(ValueError, match="asset checksum"):
        archive.read_asset(ref, asset_id, allowed={ref})
    asset.write_bytes(data)
    (location / "content.md").write_text("different content", encoding="utf-8")
    with pytest.raises(ValueError, match="content or source map checksum"):
        archive.read(ref, allowed={ref})
