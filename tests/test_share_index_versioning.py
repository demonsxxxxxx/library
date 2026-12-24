from __future__ import annotations

import io
import zipfile

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from library.share_index.extract import ExtractError, extract
from library.share_index.catalogue import CatalogueStore
from library.share_index.store import Derived, IndexStore


def _publish_text(store: IndexStore):
    assert store.begin("complete")
    assert store.phase("complete", "publishing")
    assert store.publish("complete", [Derived("a.docx", "v1", 1, 100, 1, "Current text")], 0)


@pytest.mark.parametrize("first, second", [(IndexStore, CatalogueStore), (CatalogueStore, IndexStore)])
def test_saved_access_cannot_cross_index_modes(tmp_path, first, second):
    store = first(tmp_path, "same-label")
    assert store.begin("run") and store.phase("run", "scanning")
    assert store.activate_grant("run", b"fixture", 1)
    with pytest.raises(ValueError, match="separate private directory"):
        second(tmp_path, "same-label")
    assert first(tmp_path, "same-label").grant_status() == ("active", 1)


def test_restart_marks_run_interrupted_without_clearing_index(tmp_path):
    original = IndexStore(tmp_path, "root-v1")
    _publish_text(original)
    expected = original.search("Current text")
    assert len(expected) == 1
    assert original.begin("crashed")
    restarted = IndexStore(tmp_path, "root-v1")
    assert restarted.status()["phase"] == "interrupted"
    assert restarted.search("Current text") == expected
    assert not original.phase("crashed", "publishing")


def test_source_rebinding_and_clear_fence_old_publication(tmp_path):
    first = IndexStore(tmp_path, "root-v1")
    _publish_text(first)
    assert first.begin("stale") and first.phase("stale", "publishing")
    first.clear()
    assert not first.publish("stale", [Derived("a.docx", "v2", 2, 100, 1, "Stale text")], 0)
    assert not first.search("Stale")
    _publish_text(first)
    second = IndexStore(tmp_path, "root-v2")
    assert not second.search("Current")
    assert not first.search("Current")


@pytest.mark.parametrize(('width','visible'), [
    (300, 'Only extracted text belongs in the index'),
    # The final three glyphs end beyond x=200. Do not reintroduce off-page text.
    (200, 'Only extracted text belongs in the in'),
])
async def test_pdf_extraction_uses_page_anchor_without_persistent_input(width, visible):
    pdf = PdfWriter()
    page = pdf.add_blank_page(width, 200)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    body = DecodedStreamObject()
    body.set_data(b"BT /F1 12 Tf 10 10 Td (Only extracted text belongs in the index) Tj ET")
    page[NameObject("/Contents")] = pdf._add_object(body)
    target = io.BytesIO()
    pdf.write(target)
    text = await extract("example.pdf", target.getvalue())
    assert text == f"[Page 1]\n{visible}"


async def test_docx_parse_failure_and_expansion_limit_are_distinct():
    with pytest.raises(ExtractError, match="parse"):
        await extract("broken.docx", b"not a DOCX package")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for n in range(2049):
            archive.writestr(str(n), b"")
    with pytest.raises(ExtractError, match="limit"):
        await extract("oversized.docx", buf.getvalue())
