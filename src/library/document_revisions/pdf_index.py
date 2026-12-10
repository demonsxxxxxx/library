"""Feed Library's existing PDF summary pipeline from one specific, verified revision."""
import asyncio
from pathlib import Path

from library.config import get_settings
from library.pipelines._long_index import build_retrieval_extra, fallback_section, renumber_sections
from library.pipelines.base import PipelineContext, PipelineResult
from library.pipelines.pdf import PdfPipeline
from library.tasks.ingest_guard import check_ingest_delivery

from ._weknora_worker import MAX_PDF_PAGES
from .archive import RevisionArchive
from .models import Coverage, RevisionRef
from .pdf_blank import BLANK_PAGE


async def index_pdf_revision(ctx: PipelineContext, ref: RevisionRef, pipeline: PdfPipeline) -> PipelineResult:
    if ref.document.file_id != ctx.file_id or ref.document.sha256 != ctx.sha256:
        raise ValueError("parser revision does not match ingest source")
    archive = RevisionArchive(Path(get_settings().library_home))
    revision = await asyncio.to_thread(archive.read, ref, allowed={ref})
    manifest = revision.manifest
    c = manifest.coverage
    if not isinstance(c, Coverage) or manifest.parser.name != "weknora-docreader-builtin":
        raise ValueError("unexpected parser revision for PDF ingest")
    parts: list[list[str]] = [[] for _ in c.pages]
    for row in revision.source_map:
        if row.kind != "image":  # An image reference is not transcribed evidence.
            parts[row.locator.page - 1].append(revision.content[row.content_start:row.content_end])
    figure_pages = {pg.page for pg in c.pages if pg.figure_only}
    image_only_pages = {pg.page for pg in c.pages if pg.image_only}
    blank_pages = {pg.page for pg in c.pages if pg.blank}
    coverage = {
        "unit": "page", "total_pages": c.total,
        "revision_id": str(ref.revision_id), "parser": manifest.parser.name,
        "parse_status": manifest.status, "failed_pages": list(c.failed), "partial_pages": list(c.partial),
        "indexed_pages": sum(bool(text) for text in parts), "max_index_pages": max(MAX_PDF_PAGES, c.total),
        "indexed_partial": manifest.status != "parsed",
        "partial_reasons": sorted({reason for pg in c.pages for reason in pg.warnings} - {BLANK_PAGE}),
    }
    if manifest.parser.ocr_backend:
        coverage["ocr_backend"] = manifest.parser.ocr_backend
        coverage["ocr_pages"] = [pg.page for pg in c.pages if pg.engine == "paddle_ocr"]
    if figure_pages:
        coverage["figure_pages"] = sorted(figure_pages)
    if image_only_pages:
        coverage["image_only_pages"] = sorted(image_only_pages)
    if blank_pages:
        coverage.update(blank_pages=sorted(blank_pages), blank_page_count=len(blank_pages))
    if figure_pages or image_only_pages or blank_pages:
        coverage["archived_pages"] = c.processed - len(blank_pages)
    await check_ingest_delivery()
    if not coverage["indexed_pages"]:
        if not (figure_pages or image_only_pages) and len(blank_pages) != c.total:
            raise ValueError("no mapped page text in PDF revision; scan requires authorized recognition")
        # Catalogue image or blank pages without requesting a text summary.
        if image_only_pages:
            summary = "PDF page images archived; no text was recognized. View the original pages."
        elif figure_pages:
            summary = "PDF figure pages archived; view the original for images and charts."
        else:
            summary = "PDF contains only verified blank pages; no text to index."
        sections = renumber_sections([
            fallback_section(title=f"{'Figure' if n in figure_pages else 'Image'} page {n}",
                             anchor_unit="pages", anchor_value=str(n), summary="")
            for n in sorted(figure_pages | image_only_pages)
        ])
        return PipelineResult(summary=summary, description={"sections": sections, "coverage": coverage},
                              kind="text", extra=build_retrieval_extra(sections=sections, coverage=coverage),
                              entry_extra=None, entry_catalog_path=None)
    pages = []
    for n, text in enumerate(parts, 1):
        if text:
            pages.append("\n\n".join(text))
        elif n in figure_pages:
            pages.append("[Figure page archived; inspect the original]")
        elif n in blank_pages or n in image_only_pages:
            pages.append("")  # Keep the physical index without passing this page to the model.
        else:
            pages.append("[No verified transcription for this page]")
    return await pipeline.index_revision_pages(ctx, pages, coverage)
