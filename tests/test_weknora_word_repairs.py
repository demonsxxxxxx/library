"""DOCX recovery keeps original source locators and the bounded worker output."""

import base64
import io
import json
import random
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from docx import Document
from PIL import Image

from library.document_revisions import _weknora_office_worker as worker
from library.document_revisions import weknora_office as office
from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.models import DocumentRef
from library.share_index.extract import ExtractError, extract


def _png(image):
    output = io.BytesIO()
    image.save(output, format='PNG')
    return output.getvalue()


def _save(document):
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _broken_image_edge(data, relationship_file, target=b'NULL'):
    result = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as package, ZipFile(result, 'w', compression=ZIP_DEFLATED) as copy:
        for path in package.namelist():
            blob = package.read(path)
            if path == relationship_file:
                assert b'Target="media/image1.png"' in blob
                blob = blob.replace(b'Target="media/image1.png"', b'Target="' + target + b'"')
            copy.writestr(path, blob)
    return result.getvalue()


def _run_parser(data, *, run_worker, monkeypatch):
    monkeypatch.setattr(office, 'run_worker', run_worker)
    monkeypatch.setattr(office, 'recognize_images', lambda *_a, **_kw: pytest.fail('Word images must not reach OCR'))
    return office.parse_weknora_office(
        data, document=DocumentRef(entry_id='entry', file_id='file', sha256=sha256(data)),
        filename='fixture.docx', fmt='docx', python='', checkout='', before_send=None,
    )


@pytest.mark.parametrize('side', ['header', 'footer'])
async def test_null_image_in_excluded_word_story_does_not_fail_body(tmp_path, monkeypatch, side):
    doc = Document()
    doc.add_paragraph('Searchable original paragraph')
    doc.add_table(rows=1, cols=1).cell(0, 0).text = 'Searchable table cell'
    story = getattr(doc.sections[0], side)
    story.paragraphs[0].add_run().add_picture(io.BytesIO(_png(Image.new('RGB', (8, 8), 'red'))))
    data = _broken_image_edge(_save(doc), f'word/_rels/{side}1.xml.rels')
    with pytest.raises(KeyError, match='word/NULL'):
        Document(io.BytesIO(data))
    text = await extract('fixture.docx', data, source_sync=True)
    assert 'Searchable original paragraph' in text and 'Searchable table cell' in text
    assert await extract('fixture.docx', data, source_sync=True, repair_only=True) == text
    with pytest.raises(ExtractError, match='parse'):
        await extract('fixture.docx', data)

    def parse_copy(copy, fmt, *_):
        with ZipFile(io.BytesIO(copy)) as package:
            assert f'word/{side}1.xml' not in package.namelist()
        return dict(fmt=fmt, parser='Docx2Parser', commit=office.WEKNORA_COMMIT, sha256=sha256(copy),
                    versions={}, content='Searchable original paragraph', images={})

    parsed = await _run_parser(data, run_worker=parse_copy, monkeypatch=monkeypatch)
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    revision = archive.read(ref, allowed={ref})
    assert revision.manifest.source_version.sha256 == sha256(data)
    assert 'word_excluded_header_footer_image_missing' in revision.manifest.coverage.warnings
    assert len(revision.manifest.tables) == 1
    hit, = revision.find_literal('Searchable original paragraph').hits
    assert hit.locator.paragraph == 1


@pytest.mark.parametrize('missing', ['body', 'unsupported_header_target'])
async def test_non_matching_docx_corruption_is_not_repaired(monkeypatch, missing):
    doc = Document()
    doc.add_paragraph('Body')
    image = io.BytesIO(_png(Image.new('RGB', (8, 8), 'red')))
    if missing == 'body':
        doc.add_picture(image)
        data = _broken_image_edge(_save(doc), 'word/_rels/document.xml.rels')
    else:
        doc.sections[0].header.paragraphs[0].add_run().add_picture(image)
        data = _broken_image_edge(_save(doc), 'word/_rels/header1.xml.rels', b'media/unknown.png')
    with pytest.raises(KeyError, match='word/(NULL|media/unknown.png)'):
        await _run_parser(data, run_worker=lambda *_: pytest.fail('Broken input was accepted'), monkeypatch=monkeypatch)
    with pytest.raises(ExtractError, match='parse'):
        await extract('fixture.docx', data, source_sync=True)
    with pytest.raises(ExtractError, match='not_applicable'):
        await extract('fixture.docx', data, source_sync=True, repair_only=True)


async def test_legacy_word_retry_verifies_digest_and_never_replaces_other_results(tmp_path, monkeypatch):
    from library.source_catalog import sync
    from library.source_catalog.manifest import Inventory

    doc = Document()
    doc.add_paragraph('Verified first paragraph')
    doc.sections[0].header.paragraphs[0].add_run().add_picture(io.BytesIO(_png(Image.new('RGB', (8, 8), 'red'))))
    data = _broken_image_edge(_save(doc), 'word/_rels/header1.xml.rels')
    root = tmp_path / 'source'
    folder = root / 'project'
    folder.mkdir(parents=True)
    (folder / 'recover.docx').write_bytes(data)
    (folder / 'changed.docx').write_bytes(data)
    worker = sync.SourceSync(Inventory(root, tmp_path / 'state'), 'project')
    async def legacy(path, data, **kwargs):
        return await extract(path, data)
    with monkeypatch.context() as previous:
        previous.setattr(sync, 'DOCREADER_REVISION', 2)
        previous.setattr(sync, 'extract', legacy)
        worker.refresh(day='01', owner='legacy')
        assert await worker.derive_one() == await worker.derive_one() == 'parse'
    original_read = worker.inv.read
    def changed(item, limit):
        result = original_read(item, limit)
        return result if item.path.endswith('recover.docx') else result[:-1] + b'x'
    monkeypatch.setattr(worker.inv, 'read', changed)
    assert await worker.retry_word_images() == {'candidates': 2, 'changed': 1, 'ready': 1}
    assert await worker.retry_word_images() == {'candidates': 1, 'changed': 1}
    assert worker.find('Verified first paragraph') == ['project/recover.docx']
    with worker.inv.connection() as db:
        assert sorted(tuple(r) for r in db.execute('SELECT parser,status FROM source_revision')) == [
            (2, 'parse'), (2, 'parse'), (sync.DOCREADER_REVISION, 'ready')]


async def test_worker_compacts_exact_word_media_roundtrip_without_raising_output_limit(tmp_path, monkeypatch):
    raw = _png(Image.frombytes('RGB', (64, 64), random.Random(7).randbytes(64 * 64 * 3)))
    derived = _png(Image.new('RGB', (8, 8), 'blue'))
    doc = Document()
    doc.add_picture(io.BytesIO(raw))
    doc.add_paragraph('Figure 1: Original image')
    data = _save(doc)
    encoded = base64.b64encode(raw).decode()
    encoded_derived = base64.b64encode(derived).decode()
    markdown = '![](images/original.png)\n\nFigure 1: Original image\n\n![](images/derived.png)'

    class FakeDocx2Parser:
        def __init__(self, **kwargs):
            pass

        def parse(self, payload):
            assert payload == data
            return SimpleNamespace(content=markdown, source_blocks=[],
                                   images={'images/original.png': encoded, 'images/derived.png': encoded_derived})

    def run_worker(copy, fmt, *_):
        stdout = io.BytesIO()
        modules = {'docreader.parser.docx2_parser': SimpleNamespace(Docx2Parser=FakeDocx2Parser)}
        monkeypatch.setattr(worker, 'sys', SimpleNamespace(stdin=SimpleNamespace(buffer=io.BytesIO(copy)),
                            stdout=SimpleNamespace(buffer=stdout), addaudithook=lambda _: None, modules=modules))
        monkeypatch.setattr(worker, '_load_modules', lambda *_: None)
        monkeypatch.setattr(worker, 'version', lambda _: 'test')
        monkeypatch.setattr(worker, 'MAX_OUTPUT', 1024)
        assert len(encoded) > worker.MAX_OUTPUT
        worker.main(None, fmt)
        assert len(stdout.getvalue()) <= worker.MAX_OUTPUT
        out = json.loads(stdout.getvalue())
        assert out['original_image_refs'] == {'images/original.png': sha256(raw)}
        assert out['images'] == {'images/derived.png': encoded_derived}
        return out

    parsed = await _run_parser(data, run_worker=run_worker, monkeypatch=monkeypatch)
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    revision = archive.read(ref, allowed={ref})
    hit, = revision.find_literal('Figure 1: Original image').hits
    assert hit.locator.paragraph == 2 and hit.figure.locator.paragraph == 1
    assert hit.figure.asset_id == sha256(raw)
    assert archive.read_asset(ref, sha256(raw), allowed={ref}) == raw
    assert archive.read_asset(ref, sha256(derived), allowed={ref}) == derived
