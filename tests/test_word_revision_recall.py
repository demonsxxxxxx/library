"""Word pilot: project verified OOXML, publish it, retrieve and quote the same revision."""
import io
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from library.agent.citation_manifest import prepare_finish_citation_manifest
from library.agent.tools import ToolContext
from library.agent.tools.read_files import read_files
from library.agent.tools.recall_knowledge import recall_knowledge
from library.config import get_settings
from library.db.models import Base, File, FileEntry, revision_passages
from library.document_revisions import weknora_office
from library.document_revisions.archive import RevisionArchive, sha256
from library.document_revisions.models import DocumentRef
from library.document_revisions.rebuild_word_passages import rebuild_entry
from library.llm import ToolCall
from library.pipelines.base import PipelineResult
from library.tasks.handlers.ingest_file import _persist


def _fixture():
    doc = Document()
    header = doc.sections[0].header
    header.paragraphs[0].text = 'Header identifier ZV-027'
    for n in range(12):
        header.add_paragraph(f'Header additional line {n:02d}')
    doc.sections[0].footer.paragraphs[0].text = 'Footer revision RQ-009'
    doc.add_heading('Retention', level=1)
    para = doc.add_paragraph('The acceptable interval is 14 days.', style='List Number')
    ref = OxmlElement('w:footnoteReference')
    ref.set(qn('w:id'), '7')  # internal id, not visible ordinal
    para.add_run()._r.append(ref)
    notes = Part(PackURI('/word/footnotes.xml'),
                 'application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml',
                 b'<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                 b'<w:footnote w:id="7"><w:p><w:r><w:t>Footnote exception WN-014</w:t></w:r></w:p></w:footnote>'
                 b'<w:footnote w:id="8"><w:p><w:r><w:t>Unreferenced note UX-222</w:t></w:r></w:p></w:footnote>'
                 b'</w:footnotes>', doc.part.package)
    doc.part.relate_to(notes, RT.FOOTNOTES)
    for heading in ('Intake', 'Release'):
        doc.add_heading(heading, level=1)
        doc.add_paragraph('Inspect the record.')
    for batch, sample, control in (('Batch A', 'Sample Beta', '91 mg/L'), ('Batch B', 'Sample Other', '81 mg/L')):
        table = doc.add_table(rows=3, cols=4)
        for row in table.rows[:2]:
            row._tr.get_or_add_trPr().append(OxmlElement('w:tblHeader'))
        table.cell(0, 0).text = 'Batch'
        table.cell(0, 1).text = 'Sample'
        table.cell(0, 2).merge(table.cell(0, 3)).text = 'Assay'
        for addr, value in {(1, 2): 'Measured', (1, 3): 'Control', (2, 0): batch,
                             (2, 1): sample, (2, 2): '14 mg/L', (2, 3): control }.items():
            table.cell(*addr).text = value
    image = io.BytesIO()
    Image.new('RGB', (4, 4), 'blue').save(image, format='PNG')
    blob = image.getvalue()
    doc.add_paragraph('Retention figure:').add_run().add_picture(io.BytesIO(blob))
    middle = 'Padding not relevant. ' * 4100
    doc.add_paragraph(middle.rstrip())
    doc.add_paragraph('Late clause LC-101 must be retained.')
    output = io.BytesIO()
    doc.save(output)
    table_md = ''.join(
        f'| Batch | Sample | Assay |  |\n| --- | --- | --- | --- |\n'
        f'|  |  | Measured | Control |\n| {batch} | {sample} | 14 mg/L | {control} |\n\n'
        for batch, sample, control in (('Batch A', 'Sample Beta', '91 mg/L'), ('Batch B', 'Sample Other', '81 mg/L'))
    )
    replay = ('# Retention\n\n1. The acceptable interval is 14 days.[[1]](#footnote-1)\n\n'
              '# Intake\n\nInspect the record.\n\n# Release\n\nInspect the record.\n\n'
              + table_md + 'Retention figure:![](image.png)\n\n' + middle.rstrip() + '\n\n'
              'Late clause LC-101 must be retained.\n\n1. Footnote exception WN-014 [↑](#footnote-ref-1)\n')
    return output.getvalue(), blob, replay


@pytest.fixture
async def pilot(tmp_path, monkeypatch, request):
    import base64
    from types import SimpleNamespace

    monkeypatch.setenv('LIBRARY_HOME', str(tmp_path))
    monkeypatch.setenv('WORD_REVISION_RECALL_ENABLED', 'true')
    monkeypatch.setenv('SEMANTIC_RECALL_ENABLED', 'false')
    monkeypatch.setenv('COMPRESSION_ENABLED', 'true')
    get_settings.cache_clear()
    data, blob, replay = _fixture()
    if getattr(request, 'param', None) == 'missing-cell':
        replay = replay.replace('| Batch A | Sample Beta | 14 mg/L | 91 mg/L |',
                                '| Batch A | Sample Beta |  | 91 mg/L |')
    if getattr(request, 'param', None) == 'crowded':
        replay = replay.replace('# Intake', ('acceptable interval Batch A\n\n' * 60) + '# Intake')
    document = DocumentRef(entry_id=str(uuid4()), file_id=str(uuid4()), sha256=sha256(data))
    monkeypatch.setattr(weknora_office, 'run_worker', lambda parser_input, *_: {
        'fmt': 'docx', 'parser': 'Docx2Parser', 'commit': weknora_office.WEKNORA_COMMIT,
        'sha256': sha256(parser_input), 'content': replay, 'versions': {},
        'images': {'image.png': base64.b64encode(blob).decode()},
    })

    async def image_ocr(assets, **_):
        return {key: SimpleNamespace(text='Figure identifier FI-301', warnings=()) for key in assets}

    monkeypatch.setattr(weknora_office, 'recognize_images', image_ocr)
    parsed = await weknora_office.parse_weknora_office(
        data, document=document, filename='sample.docx', fmt='docx', python='', checkout='', before_send=None,
    )
    archive = RevisionArchive(tmp_path)
    ref = parsed.publish(archive)
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            file = File(id=document.file_id, sha256=document.sha256, size_bytes=len(data), storage_key='test',
                        original_ext='docx', ingest_status='processing')
            owner = FileEntry(id=document.entry_id, file_id=file.id, display_name='sample.docx')
            alias = FileEntry(id=str(uuid4()), file_id=file.id, display_name='alias.docx')
            db.add(file)
            await db.flush()
            db.add_all([owner, alias])
            await db.commit()
            result = PipelineResult(summary='fixture', kind='text', extra=None, entry_extra=None,
                                    entry_catalog_path=None, description={'coverage': {'revision_id': str(ref.revision_id)}})
            await _persist(db, file_id=file.id, entry_id=alias.id, result=result, revision_ref=ref)
            await db.commit()
            yield db, owner, alias, file, archive, ref
    finally:
        await engine.dispose()
        get_settings.cache_clear()


CTX = ToolContext(session_id='test', conversation_id='test')


async def test_pdf_archive_passage_uses_physical_page_without_reading_original(pilot, monkeypatch):
    from library.document_revisions.models import Coverage, PageCoverage, PdfLocator
    from library.document_revisions.native import ParsedDocument

    db, _, _, _, archive, _ = pilot
    monkeypatch.setenv('PDF_REVISION_RECALL_ENABLED', 'true')
    get_settings.cache_clear()
    source = DocumentRef(entry_id=str(uuid4()), file_id=str(uuid4()), sha256='a' * 64)
    parsed = ParsedDocument(source, 'archive-fixture.pdf', 100, 'pdf')
    parsed.add('A unique archived clue PDF-TEST-016', PdfLocator(page=2))
    parsed.coverage = Coverage(total=2, processed=1, failed=(1,), partial=(2,), image_count=0, pages=(
        PageCoverage(page=1, engine='none', status='failed', warnings=('fixture_missing_text',)),
        PageCoverage(page=2, engine='text_layer', status='partial', warnings=('fixture_partial_layout',)),
    ))
    ref = parsed.publish(archive)
    file = File(id=source.file_id, sha256=source.sha256, size_bytes=100, storage_key='not-present',
                original_ext='.pdf', ingest_status='processing')
    entry = FileEntry(id=source.entry_id, file_id=file.id, display_name='archive-fixture.pdf')
    db.add(file)
    await db.flush()
    db.add(entry)
    await db.commit()
    result = PipelineResult(summary='fixture', kind='text', extra=None, entry_extra=None,
                            entry_catalog_path=None, description={'coverage': {'revision_id': str(ref.revision_id)}})
    await _persist(db, file_id=file.id, entry_id=entry.id, result=result, revision_ref=ref)
    await db.commit()

    hit, = await _recall(db, ['PDF-TEST-016'])
    result = await _read(db, entry, [hit['revision_read']])
    read, = result['results'][0]['reads']
    ev = read['extras']['revision_evidence']
    assert ev['locator']['page'] == 2 and ev['revision_id'] == str(ref.revision_id)
    manifest, err = _manifest(entry, result, [dict(quote='PDF-TEST-016', revision_id=ev['revision_id'],
                                                    source_map_id=ev['source_map_id'])])
    assert not err and manifest[0]['page'] == 2
    file.description = {'coverage': {'revision_id': str(uuid4())}}
    await db.commit()
    assert not await _recall(db, ['PDF-TEST-016'])
    assert not (await _read(db, entry, [hit['revision_read']]))['ok']


async def test_archived_pdf_link_rejects_replacement_instead_of_showing_new_original(pilot, monkeypatch, tmp_path):
    import re
    from contextlib import asynccontextmanager
    from urllib.parse import parse_qs, urlsplit

    import httpx
    from pypdf import PdfWriter

    from library.agent import runtime
    from library.agent.citation_manifest import attach_citation_manifest
    from library.api import routes_pdf_revisions as api
    from library.document_revisions.models import Coverage, PageCoverage, PdfLocator
    from library.document_revisions.native import ParsedDocument
    from library.main import app
    from library.storage.local import LocalStorage

    db, _, _, _, archive, _ = pilot
    monkeypatch.setenv('PDF_REVISION_RECALL_ENABLED', 'true')
    monkeypatch.setenv('PDF_REVISION_VIEWER_ENABLED', 'false')
    monkeypatch.setenv('LIBRARY_API_TOKEN', 'local-test-token')
    get_settings.cache_clear()

    @asynccontextmanager
    async def scope():
        yield db

    monkeypatch.setattr(api, 'session_scope', scope)
    monkeypatch.setattr(runtime, 'session_scope', scope)
    storage = LocalStorage(tmp_path / 'cited-pdf-store')
    monkeypatch.setattr('library.services.user_files.get_storage', lambda: storage)

    async def publish(entry_id, name, width):
        out = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=width, height=36)
        writer.write(out)
        raw = out.getvalue()
        doc = DocumentRef(entry_id=entry_id, file_id=str(uuid4()), sha256=sha256(raw))

        async def chunks():
            yield raw

        storage_key = await storage.put(doc.file_id, chunks())
        parsed = ParsedDocument(doc, name, len(raw), 'pdf')
        parsed.add(f'Cited archived text {width}', PdfLocator(page=1))
        parsed.coverage = Coverage(total=1, processed=1, failed=(), partial=(), image_count=0,
                                   pages=(PageCoverage(page=1, engine='text_layer', status='parsed'),))
        ref = parsed.publish(archive)
        file = File(id=doc.file_id, sha256=doc.sha256, size_bytes=len(raw), storage_key=storage_key,
                    original_ext='.pdf', mime_type='application/pdf', ingest_status='done',
                    description={'coverage': {'revision_id': str(ref.revision_id)}})
        db.add(file)
        await db.flush()
        return file, ref

    entry_id = str(uuid4())
    file, ref = await publish(entry_id, 'citation.pdf', 72)
    entry = FileEntry(id=entry_id, file_id=file.id, display_name='citation.pdf')
    db.add(entry)
    await db.commit()
    evidence = archive.read(ref, allowed={ref}).source_map[0]
    reads = await _read(db, entry, [{'revision_id': str(ref.revision_id), 'source_map_id': evidence.source_map_id}])
    manifest, err = _manifest(entry, reads, [dict(quote='Cited archived text 72', revision_id=str(ref.revision_id),
                                                 source_map_id=evidence.source_map_id)])
    assert not err
    answer = attach_citation_manifest('Verified', manifest)
    shown = await runtime._rewrite_footnotes_for_display(answer)
    url = urlsplit(re.search(r'\]\((entry:[^)]+)\)', shown)[1])
    assert url.path == entry_id
    params = parse_qs(url.query)
    assert params == {'page': ['1'], 'revision_id': [str(ref.revision_id)]}

    def clicked_page(rid):
        return f'/v1/file-entries/{url.path}/pdf-revisions/{rid}/pages/{params["page"][0]}?citation=true'

    headers = {'Authorization': 'Bearer local-test-token'}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://fixture') as client:
        assert (await client.get(clicked_page(params['revision_id'][0]).split('?')[0], headers=headers)).status_code == 404
        original = await client.get(clicked_page(params['revision_id'][0]), headers=headers)
        assert original.status_code == 200, original.text
        assert original.headers['Cache-Control'] == 'private, no-store'
        replacement, new_ref = await publish(entry_id, 'citation.pdf', 108)
        entry.file_id = replacement.id
        await db.commit()
        stale = await client.get(clicked_page(params['revision_id'][0]), headers=headers)
        assert stale.status_code == 404
        assert 'no longer available' in stale.json()['detail']
        current = await client.get(clicked_page(str(new_ref.revision_id)), headers=headers)
        assert current.status_code == 200 and current.content != original.content
        monkeypatch.setenv('PDF_REVISION_RECALL_ENABLED', 'false')
        get_settings.cache_clear()
        assert (await client.get(clicked_page(str(new_ref.revision_id)), headers=headers)).status_code == 404


async def _recall(db, terms):
    result = await recall_knowledge(db, CTX, {'text': terms, 'limit': 4})
    return [x for x in result['entries'] if 'revision_read' in x]


async def _read(db, entry, selectors):
    return await read_files(db, CTX, {'requests': [{'entry_id': entry.id, 'reads': selectors}]})


def _manifest(entry, result, quotes):
    return prepare_finish_citation_manifest(ToolCall('finish', 'finish_research', {
        'evidence_status': 'sufficient',
        'citations': [dict(entry_id=entry.id, reason='source', **quote) for quote in quotes],
    }), [{'name': 'read_files', 'output': result}])


@pytest.mark.parametrize('pilot', ['missing-cell'], indirect=True)
async def test_archived_grid_cell_is_searchable_and_citable_without_reparse(pilot, monkeypatch):
    import httpx

    from library.citations import iter_citation_footnotes
    from library.agent.citation_manifest import attach_citation_manifest
    from library.db.session import get_session
    from library.main import app

    db, owner, _, _, archive, ref = pilot
    assert '| Batch A | Sample Beta |  | 91 mg/L |' in archive.read(ref, allowed={ref}).content
    hit, = await _recall(db, ['Batch A', 'Sample Beta', 'Measured'])
    result = await _read(db, owner, [hit['revision_read'], *hit['other_revision_reads']])
    match = next((r for r in result['results'][0]['reads'] if r.get('text') == '14 mg/L'), None)
    assert match, 'verified grid-only value must be available as evidence'
    ev = match['extras']['revision_evidence']
    assert ev['locator'] == {'type': 'office', 'format': 'docx', 'table': 1, 'row': 3, 'column': 3}
    manifest, error = _manifest(owner, result, [dict(quote='14 mg/L', revision_id=ev['revision_id'],
                                                   source_map_id=ev['source_map_id'])])
    assert error is None
    footnote, = iter_citation_footnotes(attach_citation_manifest('Verified', manifest))
    assert footnote.source_map_id == ev['source_map_id']

    async def override():
        yield db

    monkeypatch.setitem(app.dependency_overrides, get_session, override)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://fixture') as client:
        endpoint = f'/v1/file-entries/{owner.id}/word-evidence/{footnote.revision_id}/{footnote.source_map_id}'
        response = await client.get(endpoint, params={'source_range': footnote.source_range})
        assert response.status_code == 200, response.text
        assert response.json()['quote'] == '14 mg/L'
        assert response.json()['locator'] == ev['locator']
        # The fourth slot in the first row is covered by the merged heading.
        assert (await client.get(endpoint.replace(footnote.source_map_id, 'cell-1-1-4'))).status_code == 404
        assert (await client.get(endpoint, params={'source_range': '0:999'})).status_code == 404


@pytest.mark.parametrize('pilot', ['crowded'], indirect=True)
async def test_mixed_recall_keeps_lower_scoring_independent_targets(pilot):
    db, owner, _, _, _, _ = pilot
    hit, = await _recall(db, ['acceptable interval', 'Batch A', 'WN-014', 'RQ-009'])
    result = await _read(db, owner, [hit['revision_read'], *hit['other_revision_reads']])
    actual = result['results'][0]['reads']
    assert any('WN-014' in r.get('text', '') for r in actual)
    assert not any('RQ-009' in r.get('text', '') for r in actual)


async def test_mixed_word_recall_and_exact_citations(pilot):
    db, owner, _, _, archive, ref = pilot
    rev = archive.read(ref, allowed={ref})
    terms = ['Batch A', 'Sample Beta', 'Measured', 'Assay', 'acceptable interval', 'WN-014', 'RQ-009']
    hit, = await _recall(db, terms)
    assert hit['entry_id'] == owner.id
    reads = [hit['revision_read'], *hit['other_revision_reads']]
    result = await _read(db, owner, [dict(s, compress=True) for s in reads])
    assert result['ok'], result
    evidence = result['results'][0]['reads']
    expected = {
        'The acceptable interval is 14 days.': {'paragraph': 2},
        'Footnote exception WN-014': {'word_part': 'word/footnotes.xml', 'footnote_id': 7, 'story_paragraph': 1},
        '14 mg/L': {'table': 1, 'row': 3, 'column': 3},
    }
    quotes = []
    for quote, address in expected.items():
        read = next((x for x in evidence if quote in x['text'] and address.items() <=
                     x['extras']['revision_evidence']['locator'].items()), None)
        assert read, (quote, [(x['text'][:100], x['extras']['revision_evidence']['locator']) for x in evidence])
        ev = read['extras']['revision_evidence']
        assert not read['extras'].get('read_compression')
        if quote == '14 mg/L':
            assert all(label in read['extras']['related_context_not_for_quote']
                       for label in ('Assay', 'Measured', 'Sample Beta', 'Batch A'))
        quotes.append(dict(quote=quote, revision_id=ev['revision_id'], source_map_id=ev['source_map_id']))
    manifest, error = _manifest(owner, result, quotes)
    assert error is None
    assert len(manifest) == 3
    for item in manifest:
        a, b = item['revision_evidence']['content_range']
        assert rev.content[a:b] == item['quote']
        assert 'page' not in item
    assert _manifest(owner, result, [dict(quotes[-1], quote='Sample Beta')])[1]
    assert _manifest(owner, result, [dict(quotes[0], page=1)])[1]

    # A column/row question needn't quote the target value to retrieve that cell.
    only_table, = await _recall(db, ['Batch A', 'Sample Beta', 'Assay', 'Measured'])
    assert only_table['revision_read']['source_map_id'] == quotes[-1]['source_map_id']


async def test_named_word_default_read_returns_citable_story_overview(pilot):
    db, owner, _, _, _, _ = pilot
    assert not await _recall(db, ['sample.docx', '页眉', '页脚', '脚注'])
    result = await _read(db, owner, [])
    assert result['ok'], result
    reads = result['results'][0]['reads']
    assert len(reads) <= 8
    assert all('revision_evidence' in r['extras'] and len(r['text']) <= 750 for r in reads)
    row = next(r for r in reads if 'WN-014' in r['text'])
    assert row['extras']['revision_evidence']['locator']['footnote_id'] == 7
    assert all('ZV-027' not in r['text'] and 'RQ-009' not in r['text'] for r in reads)


@pytest.mark.parametrize('part', ['header', 'footer'])
async def test_excluded_word_parts_are_unavailable_in_new_archive(pilot, part):
    db, owner, _, _, _, ref = pilot
    args = {'entry_id': owner.id, 'revision_id': str(ref.revision_id), 'word_questions': [
        {'question': f'Actual {part} text?', 'word_part': part},
    ]}
    response = await recall_knowledge(db, CTX, args)
    hit, = response['word_hits']
    assert hit['part_total'] == 0 and hit['next_part_offset'] is None and not hit['reads']
    assert not await _recall(db, ['ZV-027', 'RQ-009'])


async def test_scoped_word_recall_and_complete_pinned_handoff(pilot):
    db, owner, alias, _, _, ref = pilot
    questions = [{'question': 'What is the interval?', 'text': ['acceptable interval']},
                 {'question': 'What does the footnote say?'}]
    args = {'entry_id': owner.id, 'word_questions': questions}
    result = await recall_knowledge(db, CTX, args)
    scope = result['word_scope']
    assert scope == {'entry_id': owner.id, 'revision_id': str(ref.revision_id),
                     'questions': [q['question'] for q in questions]}
    assert len(result['word_hits']) == 2
    assert not (await recall_knowledge(db, CTX, dict(args, entry_id=alias.id)))['ok']
    assert not (await recall_knowledge(db, CTX, dict(args, revision_id=str(uuid4()))))['ok']

    reads = [result['word_hits'][0]['reads'][0], *result['overview_reads']]
    read_result = await _read(db, owner, reads)
    citations = []
    for number, quote in enumerate(('The acceptable interval is 14 days.', 'Footnote exception WN-014'), 1):
        read = next(r for r in read_result['results'][0]['reads'] if quote in r['text'])
        ev = read['extras']['revision_evidence']
        citations.append(dict(entry_id=owner.id, quote=quote, reason='source', word_question=number,
                              revision_id=ev['revision_id'], source_map_id=ev['source_map_id']))
    # Real dispatch stores the payload seen by the model separately when it was trimmed.
    calls = [{'name': 'recall_knowledge', 'result': result}, {'name': 'read_files', 'result': read_result}]
    finish = dict(evidence_status='sufficient', citations=citations,
                  word_answers=[{'question': 1, 'answer': '14 days.'},
                                {'question': 2, 'answer': 'Footnote exception WN-014'}])
    from library.agent.word_research import prepare_word_delivery, render_word_delivery

    def check(args, calls=calls):
        return prepare_word_delivery(ToolCall('finish', 'finish_research', args), calls)

    delivery, err = check(finish)
    assert not err
    answer = render_word_delivery(*delivery, user_message='Answer both questions.')
    assert '14 days.' in answer and 'Footnote exception WN-014' in answer
    assert '1. **What is the interval?** 14 days. [^a]' in answer
    assert '2. **What does the footnote say?** Footnote exception WN-014 [^b]' in answer
    assert answer.count('revision_id=') == 2
    assert check(dict(finish, word_answers=finish['word_answers'][:1]))[1]
    assert check(dict(finish, citations=citations[:1]))[1]
    assert check(dict(finish, citations=[dict(citations[0], revision_id=str(uuid4())), citations[1]]))[1]
    assert check(finish, [calls[0], dict(calls[1], visible_result={'ok': True, 'results': []})])[1]
    partial, err = check(dict(finish, citations=citations[:1],
                              word_answers=[finish['word_answers'][0], {'question': 2}]))
    assert not err
    assert 'Not verified' in render_word_delivery(*partial, user_message='Answer both questions.')


async def test_word_pilot_fails_closed_and_rebuilds_existing_archive(pilot, monkeypatch):
    db, owner, alias, file, archive, ref = pilot
    hits, = await _recall(db, ['Inspect the record'])
    reads = [hits['revision_read'], *hits['other_revision_reads']]
    result = await _read(db, owner, reads)
    assert result['ok']
    assert len(result['results'][0]['reads']) == 2
    assert all('paragraph' not in x['extras']['revision_evidence']['locator'] for x in result['results'][0]['reads'])
    assert _manifest(owner, result, [{'quote': 'Inspect the record.'}])[1]
    assert not (await _read(db, alias, reads))['ok']
    assert not (await _read(db, owner, [dict(reads[0], max_chars='garbage')]))['ok']
    assert not (await _read(db, owner, [dict(reads[0], paragraph_start=1)]))['ok']
    assert not await _recall(db, ['UX-222'])

    for term, quote, locs in (
        ('LC-101', 'Late clause LC-101 must be retained.', {'paragraph': 9}),
        ('FI-301', 'Figure identifier FI-301', {'paragraph': 7}),
    ):
        hit, = await _recall(db, [term])
        read = (await _read(db, owner, [hit['revision_read']]))['results'][0]['reads'][0]
        assert quote in read['text']
        ev = read['extras']['revision_evidence']
        assert locs.items() <= ev['locator'].items()
        if term == 'FI-301':
            fig = ev['figure']
            original = archive.read(ref, allowed={ref})
            assert any(x.kind == 'image' and x.source_map_id == fig['source_map_id'] for x in original.source_map)

    owner_id, file_id = owner.id, file.id
    await db.execute(delete(revision_passages))
    await db.commit()
    assert not await _recall(db, ['LC-101'])
    assert await rebuild_entry(db, owner_id)
    await db.commit()
    await db.refresh(owner)
    await db.refresh(file)
    assert file.id == file_id
    assert set((await db.scalars(select(revision_passages.c.entry_id))).all()) == {owner_id}
    restored, = await _recall(db, ['LC-101'])
    assert restored['revision_read']['revision_id'] == str(ref.revision_id)
    for attr, state in (('description', {'coverage': {'revision_id': str(uuid4())}}), ('ingest_status', 'pending')):
        old = getattr(file, attr)
        setattr(file, attr, state)
        await db.commit()
        assert not await _recall(db, ['Inspect the record'])
        assert not (await _read(db, owner, reads))['ok']
        setattr(file, attr, old)
        await db.commit()
    owner.deleted_at = datetime.now(timezone.utc)
    await db.commit()
    assert not await _recall(db, ['Inspect the record'])
    assert not (await _read(db, owner, reads))['ok']
    owner.deleted_at = None
    await db.commit()

    monkeypatch.setenv('WORD_REVISION_RECALL_ENABLED', 'false')
    get_settings.cache_clear()
    assert not await _recall(db, ['Inspect the record'])
    assert not (await _read(db, owner, reads))['ok']


async def test_word_display_links_open_exact_source_range(pilot, monkeypatch):
    import re
    from contextlib import asynccontextmanager
    from urllib.parse import parse_qs, urlsplit

    import httpx

    from library.agent import runtime
    from library.agent.citation_manifest import attach_citation_manifest
    from library.db.session import get_session
    from library.main import app

    db, owner, alias, file, archive, ref = pilot

    @asynccontextmanager
    async def scope():
        yield db

    async def override():
        yield db

    async def unexpected_lookup(*args, **kwargs):
        pytest.fail("pinned link fell back to the original text matcher")

    monkeypatch.setattr(runtime, 'session_scope', scope)
    monkeypatch.setattr(runtime, '_locate_docx_quote_block', unexpected_lookup)
    monkeypatch.setitem(app.dependency_overrides, get_session, override)
    monkeypatch.setenv('LIBRARY_API_TOKEN', 'local-test-token')
    get_settings.cache_clear()
    terms = ['acceptable interval', 'WN-014', 'FI-301', '14 mg/L']
    hit, = await _recall(db, terms)
    reads = await _read(db, owner, [hit['revision_read'], *hit['other_revision_reads']])
    rev = archive.read(ref, allowed={ref})
    quoted = []
    targets = ['The acceptable interval is 14 days.', 'Footnote exception WN-014',
               'Figure identifier FI-301', '14 mg/L']
    for quote in targets:
        read = next(item for item in reads['results'][0]['reads'] if quote in item['text'])
        ev = read['extras']['revision_evidence']
        quoted.append(dict(quote=quote, revision_id=ev['revision_id'], source_map_id=ev['source_map_id']))
    manifest, err = _manifest(owner, reads, quoted)
    assert not err
    answer = attach_citation_manifest('Verified', manifest)
    shown = await runtime._rewrite_footnotes_for_display(answer)
    hrefs = re.findall(r'\]\((entry:[^)]+)\)', shown)
    assert len(hrefs) == len(targets)
    headers = {'Authorization': 'Bearer local-test-token'}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://fixture') as client:
        for href, item in zip(hrefs, manifest, strict=True):
            url = urlsplit(href)
            values = parse_qs(url.query)
            ev = item['revision_evidence']
            a, b = ev['content_range']
            assert values == {'revision_id': [ev['revision_id']], 'source_map_id': [ev['source_map_id']],
                              'source_range': [f'{a}:{b}']}
            path = f'/v1/file-entries/{url.path}/word-evidence/{ev["revision_id"]}/{ev["source_map_id"]}'
            key = f'{path}?source_range={a}:{b}'
            assert (await client.get(key)).status_code == 401
            response = await client.get(key, headers=headers)
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload['quote'] == rev.content[a:b] == item['quote']
            assert payload['locator'] == ev['locator']
            assert payload['exact_location']
            assert response.headers['Cache-Control'] == 'private, no-store'
            assert (await client.get(f'{path}?source_range={a}:{a}', headers=headers)).status_code == 404
            assert (await client.get(path.replace(owner.id, alias.id), headers=headers)).status_code == 404
            image = await client.get(f'{path}/figure', headers=headers)
            if ev.get('figure'):
                assert image.status_code == 200
                assert image.headers['Content-Type'] == 'image/png'
                assert image.content == archive.read_asset(ref, ev['figure']['asset_id'], allowed={ref})
            else:
                assert image.status_code == 404
        file.description = {'coverage': {'revision_id': str(uuid4())}}
        await db.commit()
        assert (await client.get(key, headers=headers)).status_code == 404
