"""Local Docling Office adapter. Keep verified addresses distinct from coarse locations."""
import io
import json
import os
import re
import subprocess
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from library.pipelines._long_index import build_retrieval_extra, fallback_section, renumber_sections
from library.pipelines.base import PipelineResult

from ._anydoc_worker import MAX_INPUT
from .archive import sha256
from .models import DocumentCoverage, OfficeLocator, ParserStamp, TableData
from .native import ParsedDocument
from .office_source import SourceIndex
from .table_data import Cell, TableGrid
from .weknora_office import PARSER_NAME as WEKNORA_OFFICE, XLSX_IMAGES_NO_TEXT


def run_worker(data, fmt, python):
    if not python:
        raise ValueError("set OFFICE_DOCLING_PYTHON to the local pinned interpreter")
    env = {k:v for k,v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "USERPROFILE", "LOCALAPPDATA"}}
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", OMP_NUM_THREADS="1")
    proc = subprocess.run([str(Path(python).resolve()), "-I", "-B", str(Path(__file__).with_name("_office_worker.py")), fmt],
                          input=data, env=env, capture_output=True, timeout=120)
    if proc.returncode:
        raise ValueError("offline Office parser failed; verify dependencies and source")
    return json.loads(proc.stdout)


def parse_office(data, *, document, filename, format, python, worker=run_worker):
    if format not in {"docx","xlsx","pptx"} or not 0 < len(data) <= 16*1024**2 or sha256(data) != document.sha256:
        raise ValueError("unsupported or mismatched Office original")
    with ZipFile(io.BytesIO(data)) as z:
        if sum(i.file_size for i in z.infolist()) > 128*1024**2:
            raise ValueError("expanded Office input limit exceeded")
    out = worker(data, format, python)
    if (out["sha256"] != document.sha256 or out["fmt"] != format or out["versions"] != ["2.129.0","2.107.1"]
            or out["status"] not in {"success","partial_success"}):
        raise ValueError("invalid Docling Office export identity")
    source = SourceIndex(format,data)
    result = ParsedDocument(document,filename,len(data),format)
    result.parser_stamp = ParserStamp(name="docling-office", route="text",version="2.129.0/core-2.107.1",
                                      config_digest=sha256(b"office-simple-v1/offline/no-ocr"))
    warnings = {"document_completeness_not_certified"}
    if out["status"] != "success":
        warnings.add("component_partial")
    for item in out["items"]:
        slide = item["page"] if format=="pptx" and item["page"] in source.slides else None
        sheet = item["sheet"] if format=="xlsx" and item["sheet"] in source.sheets else None
        coarse = OfficeLocator(format=format, slide=slide, sheet=sheet)
        if "text" in item:
            text = item["text"]
            loc = source.text_locator(text,slide,coarse)
            if loc == coarse:
                warnings.add("text_address_not_verified")
            prefix = {"title":"# ","section_header":"## ","list_item":"- "}.get(item["label"], "")
            result.add(prefix+text,loc)
            continue
        g = item["grid"]
        cells = [Cell(row=v["start_row_offset_idx"],col=v["start_col_offset_idx"],rowspan=v["row_span"],
                      colspan=v["col_span"],text=v["text"],header=v["column_header"] or v["row_header"])
                 for v in g["table_cells"]]
        loc = source.table_locator(cells,slide,coarse) if format!="xlsx" else coarse
        try:
            grid = TableGrid(rows=g["num_rows"],cols=g["num_cols"],cells=cells)
        except ValueError:
            warnings.add("grid_not_verified")
        else:
            tid = f"table-{len(result.tables)+1}"
            result.tables.append(TableData(table_id=tid,locator=loc,source="native",grid=grid))
            result.add(f"### {sheet+' / ' if sheet else ''}{tid}",loc,"table",table=tid)
        for cell in cells:
            if not cell.text.strip():
                continue
            position = loc
            r,c = cell.row+1,cell.col+1
            box = item["box"]
            if sheet and box and box["coord_origin"]=="TOPLEFT" and all(
                    float(box[k]).is_integer() and box[k]>=0 for k in ("l","t")):
                col = int(box["l"])+c
                if 1 <= col <= 16384:
                    addr = f"{get_column_letter(col)}{int(box['t'])+r}"
                    if source.cells.get((sheet,addr)) == cell.text.strip():
                        position = loc.model_copy(update={"cell":addr})
            elif loc.table or loc.shape:
                position = loc.model_copy(update={"row":r,"column":c})
            if position == loc:
                warnings.add("cell_address_not_verified")
            address = position.cell or f"R{r}C{c}"
            result.add(f"{address}: {cell.text}",position)
    located = set()
    for name, loc in source.images:
        if name in source.media and result.image(source.media[name],loc):
            located.add(name)
    for name,blob in source.media.items():
        if name not in located:
            if not result.image(blob,source.loc()):
                warnings.add("unsupported_media_kept_in_original")
            else:
                warnings.add("image_occurrence_not_verified")
    if source.media:
        warnings.add("images_not_transcribed")
    has_data = int(bool(result.rows))
    result.coverage = DocumentCoverage(processed=has_data,partial=(1,) if has_data else (),
        failed=() if has_data else (1,),image_count=len(result.assets),warnings=tuple(sorted(warnings)))
    return result


def _visible_sheet_names(data: bytes) -> list[str]:
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        return [sheet.title for sheet in book.worksheets if sheet.sheet_state == "visible"]
    finally:
        book.close()


async def _summarize_xlsx_images(ctx, revision, storage, coverage):
    import asyncio

    manifest = revision.manifest
    size = manifest.source_version.size_bytes
    if storage is None or size > MAX_INPUT:
        raise ValueError("verified Excel original required for image summary")
    data = bytearray()
    async for chunk in storage.get(ctx.storage_key):
        if len(data) + len(chunk) > size:
            raise ValueError("Excel original no longer matches its revision")
        data.extend(chunk)
    if len(data) != size or sha256(data) != manifest.source_version.sha256:
        raise ValueError("Excel original no longer matches its revision")
    sheets = await asyncio.to_thread(_visible_sheet_names, bytes(data))

    name = manifest.input.filename
    title = " ".join(Path(name).stem.split())
    zh = any(re.search(r"[\u4e00-\u9fff]", value) for value in (title, *sheets))
    image_count = len(manifest.assets)
    listed = ("、" if zh else ", ").join(sheets[:6])
    if len(sheets) > 6:
        listed += "…"
    if zh:
        sheet_note = f"{len(sheets)} 个工作表（{listed}），" if listed else ""
        summary = f"《{title}》：{sheet_note}已归档 {image_count} 张图片，未识别到正文。"
        note = "工作表名称来自原件；图像内容未转录，请查看原件。"
    else:
        sheet_note = f"{len(sheets)} worksheets ({listed}); " if listed else ""
        summary = f"{title}: {sheet_note}{image_count} archived images; no body text was recognized."
        note = "Worksheet names are from the original; see the workbook for the untranscribed images."
    sections = renumber_sections([
        fallback_section(title=sheet, anchor_unit="sheet", anchor_value=sheet, summary="", key_terms=[sheet])
        for sheet in sheets[:200]
    ])
    coverage.update(source_mode="xlsx_metadata_only", image_count=image_count, sheet_count=len(sheets),
                    unit="worksheets", total_units=len(sheets), indexed_units=0)
    return PipelineResult(summary=summary, description={"text": note, "sections": sections, "coverage": coverage},
                          kind="table", extra=build_retrieval_extra(sections=sections, coverage=coverage),
                          entry_extra=None, entry_catalog_path=None)


async def index_office_revision(ctx, ref, fmt, *, storage=None):
    import asyncio
    from library.config import get_settings
    from library.pipelines._text_indexer import index_extracted_text
    from library.tasks.ingest_guard import check_ingest_delivery
    from .archive import RevisionArchive

    if ref.document.file_id != ctx.file_id or ref.document.sha256 != ctx.sha256:
        raise ValueError("Office ingest source changed")
    archive = RevisionArchive(Path(get_settings().library_home))
    revision = await asyncio.to_thread(archive.read, ref, allowed={ref})
    parser = revision.manifest.parser.name
    if parser not in {"anydoc", "docling-office", "weknora-office-builtin"}:
        raise ValueError("expected an Office revision")
    text_rows = [r for r in revision.source_map if r.kind in {"native", "ocr"}
                 and revision.content[r.content_start:r.content_end].strip()]
    warnings = list(revision.manifest.coverage.warnings)
    image_only = (fmt == "xlsx" and parser == WEKNORA_OFFICE and bool(revision.manifest.assets)
                  and XLSX_IMAGES_NO_TEXT in warnings and not text_rows)
    if not text_rows and not image_only and (parser != "anydoc" or not revision.manifest.assets):
        raise ValueError("no readable Office text to index")
    # Bound downstream indexing, not the persisted Markdown. Do not treat media links as OCR.
    if image_only:
        body = ""
    elif parser in {"anydoc", "weknora-office-builtin"}:
        # The builtin Word table rows here are archive references, not prose.
        excluded = {"image", "table"} if parser == "weknora-office-builtin" and fmt == "docx" else {"image"}
        body = "".join(revision.content[r.content_start:r.content_end] for r in revision.source_map
                       if r.kind not in excluded)
    else:
        body = "\n\n".join(revision.content[r.content_start:r.content_end] for r in text_rows)
    cap = 80000
    if len(body)>cap:
        warnings.append("index_character_limit")
    coverage = dict(revision_id=str(ref.revision_id), parser=parser, indexed_partial=True,
                    indexed_chars=min(len(body),cap), total_chars=len(body), partial_reasons=warnings)
    if revision.manifest.parser.ocr_backend:
        coverage["ocr_backend"] = revision.manifest.parser.ocr_backend
    await check_ingest_delivery()
    if image_only:
        return await _summarize_xlsx_images(ctx, revision, storage, coverage)
    return await index_extracted_text(body[:cap], ctx, kind="table" if fmt=="xlsx" else "text",
                                      pipeline=fmt, coverage=coverage)
