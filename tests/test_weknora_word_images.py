"""DOCX image references retain their original Markdown positions and source provenance."""

import base64
import io
import struct
from zipfile import ZipFile
from uuid import uuid4

import pytest
from docx import Document
from PIL import Image

from library.document_revisions import weknora_office as office
from library.document_revisions.archive import RevisionArchive, image_markdown, sha256
from library.document_revisions.models import DocumentRef, OfficeLocator


def _png(color):
    buffer = io.BytesIO()
    Image.new('RGB', (24, 24), color).save(buffer, format='PNG')
    return buffer.getvalue()


def _save(doc):
    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


def _with_emf(raw):
    # A minimal EMF header + EOF record for opaque storage (never rendered).
    emf = bytearray(108)
    struct.pack_into('<II', emf, 0, 1, 88)
    struct.pack_into('<iiiiiiii', emf, 8, 0, 0, 24, 24, 0, 0, 635, 635)
    struct.pack_into('<IIII', emf, 40, 0x464D4520, 0x10000, len(emf), 2)
    struct.pack_into('<IIIII', emf, 88, 14, 20, 0, 0, 20)
    output = io.BytesIO()
    with ZipFile(io.BytesIO(raw)) as source, ZipFile(output, 'w') as target:
        for entry in source.infolist():
            path, data = entry.filename, source.read(entry)
            if path == 'word/media/image1.png':
                path, data = 'word/media/image1.emf', emf
            elif path == 'word/_rels/document.xml.rels':
                data = data.replace(b'media/image1.png', b'media/image1.emf')
            elif path == '[Content_Types].xml':
                data = data.replace(b'</Types>', b'<Default Extension="emf" ContentType="image/x-emf"/></Types>')
            target.writestr(path, data)
    return output.getvalue(), bytes(emf)


@pytest.mark.parametrize('export_emf', [False, True])
async def test_word_figures_roundtrip_via_native_captions_without_ocr(tmp_path, monkeypatch, export_emf):
    raster = _png('blue')
    word = Document()
    word.add_picture(io.BytesIO(_png('red')))
    word.add_paragraph('图 2.3-6 对比图')
    word.add_picture(io.BytesIO(raster))
    word.add_paragraph('图 2.3-7 栅格图')
    data, emf = _with_emf(_save(word))

    monkeypatch.setattr(office, 'recognize_images', lambda *_a, **_kw: pytest.fail('Word images must not reach OCR'))
    markdown = '图 2.3-6 对比图\n\n图 2.3-7 栅格图'
    images = {}
    if export_emf:
        markdown = '![](vector.emf)\n\n' + markdown.replace('图 2.3-7', '![](raster.png)\n\n图 2.3-7')
        images = {'vector.emf': emf, 'raster.png': raster}
    parsed = await _parse(data, markdown, images, monkeypatch, paddle=True)
    store = RevisionArchive(tmp_path)
    ref = parsed.publish(store)
    rev = store.read(ref, allowed={ref})
    image, = [x for x in rev.source_map if x.kind == 'image' and x.asset_ids == (sha256(emf),)]
    hit, = rev.find_literal('图 2.3-6 对比图').hits
    assert hit.figure.source_map_id == image.source_map_id
    assert hit.locator.paragraph == 2 and hit.figure.locator.paragraph == 1
    assert image.content_end <= hit.content_range[0]
    assert rev.content[image.content_start:image.content_end] == image_markdown(sha256(emf), attachment=True)
    assert store.read_asset(ref, sha256(emf), allowed={ref}) == emf
    assert not any(r.kind == 'ocr' for r in rev.source_map)
    assert rev.manifest.parser.ocr_backend is None
    assert 'images_not_transcribed' not in rev.manifest.coverage.warnings
    raster_hit, = rev.find_literal('图 2.3-7 栅格图').hits
    assert raster_hit.locator.paragraph == 4 and raster_hit.figure.locator.paragraph == 3
    assert raster_hit.figure.asset_id == sha256(raster)
    assert store.read_asset(ref, raster_hit.figure.asset_id, allowed={ref}) == raster


async def test_ambiguous_word_caption_keeps_emf_without_calling_ocr(tmp_path, monkeypatch):
    from library.api import routes_word_evidence as api
    from starlette.responses import Response

    word = Document()
    word.add_picture(io.BytesIO(_png('red')))
    caption = '图 7 图件说明'
    word.add_paragraph(caption)
    data, emf = _with_emf(_save(word))
    monkeypatch.setattr(office, 'recognize_images', lambda *_a, **_kw: pytest.fail('EMF must not reach OCR'))
    parsed = await _parse(data, caption + '\n\n' + caption, {}, monkeypatch, paddle=True)
    assert not any(row.figure_map_id for row in parsed.rows)
    assert len(parsed.inventory) == 1 and not any(row.kind == 'ocr' for row in parsed.rows)
    assert 'word_image_not_placed_inline' in parsed.coverage.warnings

    parsed = await _parse(data, caption, {}, monkeypatch, paddle=True)
    store = RevisionArchive(tmp_path)
    ref = parsed.publish(store)
    rev = store.read(ref, allowed={ref})
    hit, = rev.find_literal(caption).hits

    async def verified_source(db, entry_id, rid, map_id):
        from library.document_revisions.word_evidence import resolve_word_evidence

        assert entry_id == ref.document.entry_id and rid == ref.revision_id
        return store, rev, resolve_word_evidence(rev, map_id)

    monkeypatch.setattr(api, '_source', verified_source)
    view = await api.view(ref.document.entry_id, ref.revision_id, hit.source_map_id, Response(), None)
    assert view['figure']['download_name'] == f'{sha256(emf)}.emf'
    download = await api.figure(ref.document.entry_id, ref.revision_id, hit.source_map_id, None)
    assert download.body == emf
    assert download.headers['content-disposition'] == f'attachment; filename="{sha256(emf)}.emf"'
    assert download.headers['content-type'] == 'image/emf'
    assert download.headers['x-content-type-options'] == 'nosniff'


async def _parse(doc, markdown, images, monkeypatch, *, paddle=False):
    ref = DocumentRef(file_id='file', entry_id=str(uuid4()), sha256=sha256(doc))
    monkeypatch.setattr(office, 'run_worker', lambda *_: {
        'fmt': 'docx', 'parser': 'Docx2Parser', 'commit': office.WEKNORA_COMMIT,
        'sha256': ref.sha256, 'content': markdown, 'versions': {},
        'images': {name: base64.b64encode(blob).decode() for name, blob in images.items()},
    })
    return await office.parse_weknora_office(doc, document=ref, filename='fixture.docx', fmt='docx',
                                            python='', checkout='', before_send=None, paddle=paddle)


@pytest.mark.parametrize('revision_tag', [None, 'w:del', 'w:moveFrom'])
async def test_skip_header_footer_before_conversion_and_ocr(tmp_path, monkeypatch, revision_tag):
    from zipfile import ZipFile

    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    from library.document_revisions.office import index_office_revision
    from library.pipelines import _text_indexer

    shared = _png('green')
    header_only = _png('red')
    footer_only = _png('blue')
    doc = Document()
    doc.add_paragraph('Body figure ').add_run().add_picture(io.BytesIO(shared))
    # A deleted body image can leave an unused relationship in document.xml.rels.
    stale = doc.add_paragraph()
    stale.add_run().add_picture(io.BytesIO(header_only))
    stale_run = stale.runs[0]._r
    stale_rid = next(stale_run.iter(qn('a:blip'))).get(qn('r:embed'))
    if revision_tag:
        # Final-view body has neither revision, even though the relationship is live in OOXML.
        hidden = OxmlElement(revision_tag)
        stale._p.addnext(hidden)
        hidden.append(stale._p)
    else:
        stale._p.getparent().remove(stale._p)
    section = doc.sections[0]
    section.header.paragraphs[0].text = 'Header version H-071'
    for image in (shared, header_only):
        section.header.paragraphs[0].add_run().add_picture(io.BytesIO(image))
    section.first_page_footer.paragraphs[0].text = 'Footer version F-031'
    section.first_page_footer.paragraphs[0].add_run().add_picture(io.BytesIO(footer_only))
    note_ref = OxmlElement('w:footnoteReference')
    note_ref.set(qn('w:id'), '7')
    doc.paragraphs[0].add_run()._r.append(note_ref)
    note = Part(PackURI('/word/footnotes.xml'),
                'application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml',
                b'<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                b'<w:footnote w:id="7"><w:p><w:r><w:t>Footnote retained</w:t></w:r></w:p></w:footnote>'
                b'</w:footnotes>', doc.part.package)
    doc.part.relate_to(note, RT.FOOTNOTES)
    original = _save(doc)
    ref = DocumentRef(file_id='file', entry_id=str(uuid4()), sha256=sha256(original))

    def worker(data, fmt, *_):
        with ZipFile(io.BytesIO(data)) as archive:
            assert not any(n.startswith(('word/header', 'word/footer')) for n in archive.namelist())
            assert archive.read('word/footnotes.xml') == note.blob
            media = [archive.read(n) for n in archive.namelist() if n.startswith('word/media/')]
            assert media == [shared]
        copy = Document(io.BytesIO(data))
        assert all(n.tag not in {qn('w:headerReference'), qn('w:footerReference')}
                   for s in copy.element.body.iter(qn('w:sectPr')) for n in s)
        assert [p.text for p in copy.paragraphs] == ['Body figure ']
        assert stale_rid not in copy.part.rels
        assert stale_rid not in {node.get(qn('r:embed')) for node in copy.element.iter(qn('a:blip'))}
        return dict(fmt=fmt, parser='Docx2Parser', commit=office.WEKNORA_COMMIT, sha256=sha256(data), versions={},
                    content='Body figure ![](images/a.png)',
                    images={'images/a.png': base64.b64encode(shared).decode()})

    monkeypatch.setattr(office, 'run_worker', worker)
    monkeypatch.setattr(office, 'recognize_images', lambda *_a, **_kw: pytest.fail('Word images must not reach OCR'))
    parsed = await office.parse_weknora_office(original, document=ref, filename='fixture.docx', fmt='docx',
                                               python='', checkout='', before_send=None)
    archive = RevisionArchive(tmp_path)
    revision_ref = parsed.publish(archive)
    revision = archive.read(revision_ref, allowed={revision_ref})
    assert revision.manifest.source_version.sha256 == ref.sha256
    assert revision.manifest.source_version.size_bytes == len(original)
    assert revision.manifest.coverage.image_count == 1
    assert {r.locator.word_part for r in revision.source_map if r.locator.word_part} == {'word/footnotes.xml'}
    assert 'H-071' not in revision.content and 'F-031' not in revision.content
    figure, = [row for row in revision.source_map if row.kind == 'image']
    assert figure.locator.paragraph == 1 and figure.asset_ids == (sha256(shared),)
    note_hit, = revision.find_literal('Footnote retained').hits
    assert note_hit.locator.footnote_id == 7
    assert Document(io.BytesIO(original)).sections[0].header.paragraphs[0].text == 'Header version H-071'

    async def index(body, *args, **kwargs):
        assert 'Footnote retained' in body
        assert 'H-071' not in body and 'F-031' not in body
        return 'indexed'

    monkeypatch.setenv('LIBRARY_HOME', str(tmp_path))
    monkeypatch.setattr(_text_indexer, 'index_extracted_text', index)
    from library.config import get_settings
    get_settings.cache_clear()
    try:
        assert await index_office_revision(ref, revision_ref, 'docx') == 'indexed'
    finally:
        get_settings.cache_clear()


def test_repacked_word_has_a_separate_worker_budget(monkeypatch):
    from types import SimpleNamespace

    from library.document_revisions import _weknora_office_worker as worker
    from library.document_revisions._anydoc_worker import check_package

    raw = _save(Document())
    fake_bytes = io.BytesIO(raw)
    stdout = io.BytesIO()

    class Parser:
        def __init__(self, **kwargs):
            pass

        def parse(self, data):
            assert data == raw
            return SimpleNamespace(content='body', source_blocks=[], images={})

    def load(*args):
        monkeypatch.setitem(worker.sys.modules, 'docreader.parser.docx2_parser', SimpleNamespace(Docx2Parser=Parser))

    monkeypatch.setattr(worker, 'MAX_INPUT', len(raw) - 1)
    monkeypatch.setattr(worker, '_load_modules', load)
    monkeypatch.setattr(worker, 'version', lambda name: 'test')
    monkeypatch.setattr(worker, 'sys', SimpleNamespace(
        stdin=SimpleNamespace(buffer=fake_bytes), stdout=SimpleNamespace(buffer=stdout),
        addaudithook=lambda fn: None, modules={},
    ))
    with pytest.raises(ValueError, match='invalid Office input'):
        check_package(raw, 'docx', max_input=worker.MAX_INPUT)
    worker.main(None, 'docx')
    assert b'"content": "body"' in stdout.getvalue()


async def test_inline_images_keep_markdown_order_instead_of_media_order(tmp_path, monkeypatch):
    img_a, img_b = _png('red'), _png('blue')
    doc = Document()
    # The order in which relationships/media are created differs from display order.
    b = doc.add_paragraph('Second figure ')
    b.add_run().add_picture(io.BytesIO(img_b))
    a = b.insert_paragraph_before('First figure ')
    a.add_run().add_picture(io.BytesIO(img_a))
    doc.add_paragraph('Following text')
    markdown = 'First figure ![](images/a.png)\n\nSecond figure ![](images/b.png)\n\nFollowing text'
    parsed = await _parse(_save(doc), markdown, {'images/a.png': img_a, 'images/b.png': img_b}, monkeypatch)
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    revision = archive.read(ref, allowed={ref})
    assert revision.content == (f'First figure {image_markdown(sha256(img_a))}\n\n'
                                f'Second figure {image_markdown(sha256(img_b))}\n\nFollowing text')
    assert [row.locator for row in revision.source_map if row.kind == 'image'] == [
        OfficeLocator(format='docx', paragraph=1), OfficeLocator(format='docx', paragraph=2),
    ]


async def test_word_image_in_table_keeps_structure_and_adjacent_cell_mappings(tmp_path, monkeypatch):
    image = _png('green')
    doc = Document()
    left, right = doc.add_table(rows=1, cols=2).rows[0].cells
    left.text = 'Left cell '
    left.paragraphs[0].add_run().add_picture(io.BytesIO(image))
    right.text = 'Right cell'
    text = '| Left cell ![Figure](<images/a.png> "title") | Right cell |\n| --- | --- |\n'
    parsed = await _parse(_save(doc), text, {'images/a.png': image}, monkeypatch)
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    revision = archive.read(ref, allowed={ref})
    assert revision.content == (f'| Left cell {image_markdown(sha256(image))} | Right cell |\n'
                                '| --- | --- |\n\n\n<!-- table-1 -->')
    figure, = [row for row in revision.source_map if row.kind == 'image']
    assert figure.locator == OfficeLocator(format='docx', table=1, row=1, column=1)
    assert revision.find_literal('Left cell').hits[0].locator == figure.locator
    assert revision.find_literal('Right cell').hits[0].locator.column == 2


async def test_repeated_inline_asset_keeps_two_occurrences_without_ocr(tmp_path, monkeypatch):
    image = _png('green')
    asset_id = sha256(image)
    doc = Document()
    for text in ('First figure ', 'Second figure '):
        doc.add_paragraph(text).add_run().add_picture(io.BytesIO(image))

    monkeypatch.setattr(office, 'recognize_images', lambda *_a, **_kw: pytest.fail('Word images must not reach OCR'))
    text = 'First figure ![](images/a.png)\n\nSecond figure ![](images/b.png)'
    parsed = await _parse(_save(doc), text, {'images/a.png': image, 'images/b.png': image},
                          monkeypatch, paddle=True)
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    revision = archive.read(ref, allowed={ref})
    assert len(revision.manifest.assets) == 1
    figures = [row for row in revision.source_map if row.kind == 'image']
    assert [figure.locator.paragraph for figure in figures] == [1, 2]
    assert all(figure.asset_ids == (asset_id,) for figure in figures)
    assert not any(row.kind == 'ocr' for row in revision.source_map)


async def test_legacy_word_ocr_archive_still_resolves_image(tmp_path, monkeypatch):
    image = _png('green')
    doc = Document()
    doc.add_paragraph('Original figure ').add_run().add_picture(io.BytesIO(image))
    parsed = await _parse(_save(doc), 'Original figure ![](a.png)', {'a.png': image}, monkeypatch)
    figure, = [row for row in parsed.rows if row.kind == 'image']
    parsed.add('\n\n', figure.locator)
    parsed.add('Archived OCR text', figure.locator, 'ocr', asset=sha256(image), figure_map_id=figure.source_map_id)
    parsed.parser_stamp = parsed.parser_stamp.model_copy(update={'ocr_backend': 'paddle-layout-v1', 'route': 'mixed'})
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    hit, = archive.read(ref, allowed={ref}).find_literal('Archived OCR text').hits
    assert hit.figure.source_map_id == figure.source_map_id
    assert archive.read_asset(ref, hit.figure.asset_id, allowed={ref}) == image


async def test_output_only_duplicate_images_do_not_claim_original_position(monkeypatch):
    image = _png('green')
    doc = Document()
    doc.add_paragraph('Only original ').add_run().add_picture(io.BytesIO(image))
    text = 'Only original ![](images/a.png)\n\nCopied ![](images/a.png)'
    parsed = await _parse(_save(doc), text, {'images/a.png': image}, monkeypatch)
    figures = [row for row in parsed.rows if row.kind == 'image']
    assert len(figures) == 2
    assert all(row.locator == OfficeLocator(format='docx') for row in figures)
    assert 'image_occurrence_not_verified' in parsed.coverage.warnings


async def test_reference_missing_or_inside_code_does_not_activate(tmp_path, monkeypatch):
    image = _png('green')
    doc = Document()
    doc.add_paragraph('Origin ').add_run().add_picture(io.BytesIO(image))
    text = ('Origin\n\n`![](images/a.png)`\n\n```md\n![](images/a.png)\n```\n\n'
            '![](https://example.test/missing.png)\n\n'
            '<IMG src="https://example.test/missing.png">\n\nAfter text')
    parsed = await _parse(_save(doc), text, {'images/a.png': image}, monkeypatch)
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    revision = archive.read(ref, allowed={ref})
    assert '`![](images/a.png)`' in revision.content
    assert '```md\n![](images/a.png)\n```' in revision.content
    assert 'https://example.test/missing.png' not in revision.content
    assert revision.content.endswith(image_markdown(sha256(image)))
    assert '<!-- 未定位到正文的图片 -->' in revision.content
    assert 'docreader_image_reference_unresolved' in revision.manifest.coverage.warnings


@pytest.mark.parametrize('text, export', [
    ('![](images/a.png)', True),
    ('| ![](images/a.png) | |\n| --- | --- |', True),
    ('', False),
])
async def test_image_only_docx_does_not_treat_markdown_or_appendix_as_native(text, export, monkeypatch):
    image = _png('green')
    doc = Document()
    doc.add_picture(io.BytesIO(image))
    exports = {'images/a.png': image} if export else {}
    monkeypatch.setattr(office, 'recognize_images', lambda *_a, **_kw: pytest.fail('Word images must not reach OCR'))
    with pytest.raises(ValueError, match='no readable Office text'):
        await _parse(_save(doc), text, exports, monkeypatch, paddle=True)
