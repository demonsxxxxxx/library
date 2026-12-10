from pathlib import Path
from random import Random

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

from library.document_revisions.pdf_shards import PdfShardTooLarge, count_pdf_pages, make_pdf_shard


def _pdf(path: Path, *, pages: int, padding: int = 0) -> None:
    writer = PdfWriter()
    random = Random(0)
    for index in range(pages):
        page = writer.add_blank_page(width=200 + index, height=304 + index)
        if index % 2:
            page.rotate(90)
        content = DecodedStreamObject()
        # Keep a stream comment incompressible enough to exceed the physical
        # size limit even when PDFium recompresses it.
        comment = random.randbytes(padding).replace(b"\r", b"x").replace(b"\n", b"x")
        content.set_data(f"{index} 5 m 8 8 l S\n%".encode() + comment + b"\n")
        page[NameObject("/Contents")] = writer._add_object(content)
    writer.write(path)


def test_physical_shard_preserves_origin_order_and_geometry(tmp_path):
    original = tmp_path / "原件.pdf"
    output = tmp_path / "片.pdf"
    _pdf(original, pages=5)
    assert count_pdf_pages(original) == 5

    end, size = make_pdf_shard(original, output, first=2, last=4, max_bytes=16 << 20)

    assert (end, size) == (4, output.stat().st_size)
    assert count_pdf_pages(output) == 3
    with output.open("rb") as stream:
        pages = PdfReader(stream).pages
        assert [(float(p.mediabox.width), float(p.mediabox.height), p.rotation) for p in pages] == [
            (201, 305, 90), (202, 306, 0), (203, 307, 90),
        ]
        assert [p.get_contents().get_data().split(b" ", 1)[0] for p in pages] == [b"1", b"2", b"3"]
    assert count_pdf_pages(original) == 5


def test_shard_checks_actual_written_bytes_and_halves(tmp_path):
    original = tmp_path / "many.pdf"
    output = tmp_path / "part.pdf"
    _pdf(original, pages=3, padding=9 << 20)
    assert original.stat().st_size > 16 << 20

    end, size = make_pdf_shard(original, output, first=1, last=3, max_bytes=16 << 20)

    assert end == 1
    assert 9 << 20 < size <= 16 << 20
    assert output.stat().st_size == size
    assert count_pdf_pages(output) == 1


def test_oversize_single_page_has_no_output(tmp_path):
    original = tmp_path / "huge-page.pdf"
    output = tmp_path / "part.pdf"
    _pdf(original, pages=1, padding=17 << 20)

    with pytest.raises(PdfShardTooLarge, match="physical page 1 exceeds 16777216 bytes"):
        make_pdf_shard(original, output, first=1, last=1, max_bytes=16 << 20)

    assert not output.exists()
    assert count_pdf_pages(original) == 1


def test_does_not_replace_an_existing_destination(tmp_path):
    original = tmp_path / "original.pdf"
    output = tmp_path / "existing.pdf"
    _pdf(original, pages=1)
    output.write_bytes(b"keep this output")

    with pytest.raises(FileExistsError):
        make_pdf_shard(original, output, first=1, last=1, max_bytes=16 << 20)
    with pytest.raises(FileExistsError):
        make_pdf_shard(original, original, first=1, last=1, max_bytes=16 << 20)

    assert output.read_bytes() == b"keep this output"
    assert count_pdf_pages(original) == 1


def test_out_of_range_is_not_published(tmp_path):
    original = tmp_path / "short.pdf"
    output = tmp_path / "part.pdf"
    _pdf(original, pages=1)

    with pytest.raises(ValueError, match="physical page 2 is out of range") as error:
        make_pdf_shard(original, output, first=1, last=2, max_bytes=16 << 20)

    assert not isinstance(error.value, PdfShardTooLarge)
    assert not output.exists()


@pytest.mark.parametrize("password", ["", "must-not-open"])
def test_encrypted_source_cannot_be_rewritten_to_unencrypted_shard(tmp_path, password):
    from library.document_revisions.encrypted_input import EncryptedDocument

    original = tmp_path / "encrypted.pdf"
    shard = tmp_path / "part.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=304)
    writer.encrypt(password)
    writer.write(original)

    with pytest.raises(EncryptedDocument, match="encrypted_document_skipped"):
        make_pdf_shard(original, shard, first=1, last=1, max_bytes=16 << 20)
    assert not shard.exists()


def test_checkpoint_rejects_changed_paddle_destination():
    from library.config import Settings
    from library.document_revisions.models import DocumentRef
    from library.document_revisions.sharded_ingest import _checkpoint_settings, _validated_checkpoint

    source = DocumentRef(entry_id="e", file_id="f", sha256="a" * 64)
    one = Settings(_env_file=None, pdf_revision_paddle_ocr_enabled=True,
                   pdf_revision_paddle_ocr_endpoint="https://ocr-a.example.invalid/layout-parsing")
    two = one.model_copy(update={"pdf_revision_paddle_ocr_endpoint": "https://ocr-b.example.invalid/layout-parsing"})
    saved = _checkpoint_settings(source, 20, one)
    assert "ocr-a.example.invalid" not in str(saved)
    assert _validated_checkpoint(saved, _checkpoint_settings(source, 20, one)) == saved
    with pytest.raises(ValueError, match="PDF checkpoint source or parser changed"):
        _validated_checkpoint(saved, _checkpoint_settings(source, 20, two))
    legacy = {k: v for k, v in saved.items() if k != "ocr_page_selection"}
    with pytest.raises(ValueError, match="PDF checkpoint source or parser changed"):
        _validated_checkpoint(legacy, saved)


@pytest.mark.parametrize("args", [{}, {"pdf_text_view": "prose"}, {"numeric_check": {}}])
async def test_large_weknora_revision_never_enters_whole_file_read(args):
    from types import SimpleNamespace

    from library.pipelines.pdf import PdfPipeline

    row = SimpleNamespace(
        size_bytes=(16 << 20) + 1, storage_key="fixture",
        description={"coverage": {"revision_id": "archive", "parser": "weknora-docreader-builtin"}},
    )

    class NoWholeFileRead:
        def get(self, key):
            pytest.fail("sharded PDF entered the whole-file read path")

    result = await PdfPipeline().read_segment(file_row=row, args=args, storage=NoWholeFileRead())
    assert "revision" in result.error.lower()


@pytest.mark.parametrize("size,coverage", [
    ((16 << 20) + 1, {}),
    (16 << 20, {"parser": "legacy"}),
])
async def test_unversioned_pdf_reads_keep_existing_dispatch(size, coverage, monkeypatch):
    from types import SimpleNamespace

    from library.pipelines.base import SegmentResult
    from library.pipelines.pdf import PdfPipeline

    row = SimpleNamespace(size_bytes=size, storage_key="fixture", description={"coverage": coverage})

    async def read(storage, key):
        assert key == row.storage_key
        return b"pdf"

    pipeline = PdfPipeline()
    monkeypatch.setattr(pipeline, "_read_bytes", read)
    monkeypatch.setattr(pipeline, "_slice", lambda data, *args, **kwargs: SegmentResult(text=data.decode()))
    assert (await pipeline.read_segment(file_row=row, args={}, storage=object())).text == "pdf"
