"""Local, append-only PDF revision storage and scoped evidence reads."""

import hashlib
import json
import os
import shutil
import sys
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from uuid import UUID

from .layout import (
    CAPTION_REGION_KINDS, FIGURE_PROJECTION, FIGURE_REGION_KINDS, Layout, caption_pairs, table_group, under_figure,
)
from .models import (
    EMF_MIME, Coverage, DocumentCoverage, DocumentRef, DocxInput, DocxLocator, EvidenceHit, FigureLink, LiteralResult,
    Manifest, OfficeLocator, PdfInput, PdfLocator, PptxInput, RevisionRef, SourceMapRow, Status, TableData, XlsxInput,
)

ASSET_SCHEME = "kb-asset://"
PDF_OCR_BACKENDS = {"paddle_ocr": "paddle-layout-v1", "apple_vision": "apple-vision"}


def _archive_path(path: Path) -> Path:
    # A UUID directory plus a content-addressed image name can exceed MAX_PATH
    # under a valid Library Home. Normalize before using the Win32 long-path prefix.
    absolute = os.path.abspath(path)
    if sys.platform == "win32" and not absolute.startswith("\\\\?\\"):
        if absolute.startswith("\\\\"):
            absolute = "\\\\?\\UNC\\" + absolute[2:]
        else:
            absolute = "\\\\?\\" + absolute
    return Path(absolute)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def archive_status(coverage: Coverage | DocumentCoverage) -> Status:
    if coverage.processed == 0:
        return "failed"
    return "partial" if coverage.failed or coverage.partial else "parsed"


def image_markdown(asset_id: str, *, attachment: bool = False) -> str:
    if attachment:
        return f"[EMF original]({ASSET_SCHEME}{asset_id})"
    return f"![PDF image]({ASSET_SCHEME}{asset_id})"


@dataclass(frozen=True)
class Revision:
    manifest: Manifest
    content: str
    source_map: tuple[SourceMapRow, ...]
    layout: Layout | None = None
    tables: tuple[TableData, ...] = ()

    def figure_link(self, row: SourceMapRow) -> FigureLink | None:
        if row.figure_map_id is None:
            return None
        target = next(item for item in self.source_map if item.source_map_id == row.figure_map_id)
        return FigureLink(source_map_id=target.source_map_id, locator=target.locator, asset_id=target.asset_ids[0])

    def _hit(self, row: SourceMapRow, start: int, end: int) -> EvidenceHit:
        return EvidenceHit(
            ref=self.manifest.ref, source_map_id=row.source_map_id, content_range=(start, end),
            quote=self.content[start:end], locator=row.locator, asset_ids=row.asset_ids, figure=self.figure_link(row),
        )

    def find_literal(self, query: str) -> LiteralResult:
        """Exact matches within a mapped text range; no inference across locators."""
        if not query.strip():
            raise ValueError("literal query must not be blank")
        hits = []
        for row in self.source_map:
            if row.kind == "image":
                continue
            start = row.content_start
            while (at := self.content.find(query, start, row.content_end)) != -1:
                hits.append(self._hit(row, at, at + len(query)))
                start = at + len(query)
        return LiteralResult(hits=tuple(hits), coverage=self.manifest.coverage)


class RevisionArchive:
    """Use an explicitly supplied, private local root; no Library DB or global settings."""

    def __init__(self, root: Path) -> None:
        self._root = _archive_path(root / "document-revisions")

    def read(self, ref: RevisionRef, *, allowed: Collection[RevisionRef]) -> Revision:
        if ref not in allowed:
            raise PermissionError("revision is outside the allowed scope")
        return self._load(self._root / str(ref.revision_id), ref)

    def read_manifest(self, ref: RevisionRef, *, allowed: Collection[RevisionRef]) -> Manifest:
        if ref not in allowed:
            raise PermissionError("revision is outside the allowed scope")
        return self._manifest(self._root / str(ref.revision_id), ref)

    def read_pdf_page(self, ref: RevisionRef, page: int, *, allowed: Collection[RevisionRef]) -> dict:
        manifest = self.read_manifest(ref, allowed=allowed)
        coverage = manifest.coverage
        if not isinstance(coverage, Coverage) or not 1 <= page <= coverage.total:
            raise ValueError("invalid physical page")
        directory = self._root / str(ref.revision_id)
        preview = directory / "preview-pages"
        try:
            index = json.loads((preview / "index.json").read_bytes())
        except FileNotFoundError:
            revision = self._load(directory, ref, verify_assets=False)
            rows = (r for r in revision.source_map if r.locator.page == page)
            return _pdf_page(revision, page, rows)
        if not isinstance(index, dict) or index.get("source") != _preview_source(manifest):
            raise ValueError("preview index belongs to another archive")
        digests = index.get("pages")
        if not isinstance(digests, list) or len(digests) != coverage.total:
            raise ValueError("invalid preview page inventory")
        data = (preview / f"{page}.json").read_bytes()
        if sha256(data) != digests[page - 1]:
            raise ValueError("preview page checksum mismatch")
        return json.loads(data)

    def read_indexed_file(self, revision_id: UUID, *, file_id: str, sha256: str, size_bytes: int) -> Revision:
        """Follow a trusted catalogue pointer for an already-authorized physical file.

        The indexed revision may have been published under a different alias of
        that same file. Entry-scoped viewer requests must use read(), not this method.
        """
        directory = self._root / str(revision_id)
        manifest = Manifest.model_validate_json((directory / "manifest.json").read_bytes())
        if (manifest.revision_id, manifest.file_id, manifest.source_version.sha256,
                manifest.source_version.size_bytes) != (revision_id, file_id, sha256, size_bytes):
            raise ValueError("indexed revision does not belong to this file version")
        return self._load(directory, manifest.ref, verify_assets=False)

    def versions(self, document: DocumentRef, *, delivery_id: str | None = None) -> list[RevisionRef]:
        """List matching manifests; use read() to verify any revision before reuse."""
        if not self._root.exists():
            return []
        versions = []
        for folder in self._root.iterdir():
            try:
                rid = UUID(folder.name)
            except ValueError:  # staging directories are never visible
                continue
            path = folder / "manifest.json"
            try:
                manifest = Manifest.model_validate_json(path.read_bytes())
            except (FileNotFoundError, ValueError):
                # A broken/unpublished sibling must not hide this entry’s healthy revisions.
                continue
            if (manifest.ref.document == document and manifest.revision_id == rid
                    and (delivery_id is None or manifest.delivery_id == delivery_id)):
                versions.append((path.stat().st_mtime_ns, manifest.ref))
        return [ref for _, ref in sorted(versions, key=lambda pair: pair[0], reverse=True)]

    def read_hit(
        self, ref: RevisionRef, hit: EvidenceHit, *, allowed: Collection[RevisionRef],
    ) -> EvidenceHit:
        if hit.ref != ref:
            raise ValueError("hit belongs to a different revision or original")
        revision = self.read(ref, allowed=allowed)
        start, end = hit.content_range
        for row in revision.source_map:
            if (row.source_map_id == hit.source_map_id and row.kind != "image"
                    and row.content_start <= start < end <= row.content_end):
                actual = revision._hit(row, start, end)
                if actual == hit:
                    return actual
                break
        raise ValueError("hit does not match the archived evidence")

    def read_asset(
        self, ref: RevisionRef, asset_id: str, *, allowed: Collection[RevisionRef], verify_revision: bool = True,
    ) -> bytes:
        manifest = (self.read(ref, allowed=allowed).manifest if verify_revision
                    else self.read_manifest(ref, allowed=allowed))
        for asset in manifest.assets:
            if asset.asset_id == asset_id:
                data = (self._root / str(ref.revision_id) / "assets" / asset.filename).read_bytes()
                if len(data) != asset.size_bytes or sha256(data) != asset_id:
                    raise ValueError("archived asset checksum mismatch")
                return data
        raise KeyError("asset is not in this revision")

    def _publish(
        self, manifest: Manifest, content: bytes, source_map: bytes, assets: Mapping[str, bytes | Path],
        layout: bytes | None = None, tables: Mapping[str, bytes] | None = None,
    ) -> None:
        # Archive directories have only one writer, via this method. A valid
        # existing revision is nonempty and cannot be replaced by a dir rename.
        self._root.mkdir(parents=True, exist_ok=True)
        dest = self._root / str(manifest.revision_id)
        if os.path.lexists(dest):
            raise FileExistsError(dest)
        with TemporaryDirectory(prefix=".stage-", dir=self._root) as scratch:
            stage = Path(scratch) / "revision"
            stage.mkdir()
            (stage / "assets").mkdir()
            tables = tables or {}
            if set(tables) != {table.table_id for table in manifest.tables}:
                raise ValueError("table inventory does not match manifest")
            if tables:
                (stage / "tables").mkdir()
                for table in manifest.tables:
                    (stage / "tables" / f"{table.table_id}.json").write_bytes(tables[table.table_id])
            if layout is not None:
                (stage / "layout.json").write_bytes(layout)
            (stage / "content.md").write_bytes(content)
            (stage / "source-map.jsonl").write_bytes(source_map)
            (stage / "manifest.json").write_text(manifest.model_dump_json() + "\n", encoding="utf-8")
            if set(assets) != {asset.asset_id for asset in manifest.assets}:
                raise ValueError("asset bytes do not match the manifest")
            for asset in manifest.assets:
                data = assets[asset.asset_id]
                target = stage / "assets" / asset.filename
                if isinstance(data, Path):
                    shutil.copyfile(data, target)
                else:
                    if sha256(data) != asset.asset_id:
                        raise ValueError("asset checksum mismatch before publication")
                    target.write_bytes(data)
            revision = self._load(stage, manifest.ref)
            if isinstance(manifest.coverage, Coverage):
                _write_pdf_preview(stage, revision)
            # Windows can briefly hold a child file open after validation. Retry
            # only the rename; do not replace the destination or change permissions.
            for delay in (0.05, 0.15, 0.35, None):
                try:
                    stage.rename(dest)
                    break
                except PermissionError as exc:
                    if delay is None or getattr(exc, "winerror", None) not in (5, 32) or dest.exists():
                        raise
                    time.sleep(delay)

    @staticmethod
    def _manifest(directory: Path, ref: RevisionRef) -> Manifest:
        manifest = Manifest.model_validate_json((directory / "manifest.json").read_bytes())
        if manifest.ref != ref:
            raise ValueError("archive does not belong to the requested revision and original")
        return manifest

    @staticmethod
    def _load(directory: Path, ref: RevisionRef, *, verify_assets: bool = True) -> Revision:
        manifest = RevisionArchive._manifest(directory, ref)
        content = (directory / "content.md").read_bytes()
        mapping = (directory / "source-map.jsonl").read_bytes()
        if sha256(content) != manifest.content_sha256 or sha256(mapping) != manifest.source_map_sha256:
            raise ValueError("archive content or source map checksum mismatch")
        rows = tuple(SourceMapRow.model_validate_json(line) for line in mapping.splitlines())
        layout = None
        if manifest.layout_sha256 is not None:
            data = (directory / "layout.json").read_bytes()
            if sha256(data) != manifest.layout_sha256:
                raise ValueError("layout checksum mismatch")
            layout = Layout.model_validate_json(data)
            layout.check_source(ref.document.sha256, manifest.coverage.total)
        tables = []
        for item in manifest.tables:
            data = (directory / "tables" / f"{item.table_id}.json").read_bytes()
            if sha256(data) != item.sha256:
                raise ValueError("archived table checksum mismatch")
            table = TableData.model_validate_json(data)
            if table.table_id != item.table_id:
                raise ValueError("wrong archived table")
            tables.append(table)
        revision = Revision(manifest, content.decode("utf-8"), rows, layout, tuple(tables))
        _validate_projection(revision)
        if not verify_assets:
            return revision
        for asset in manifest.assets:
            path = directory / "assets" / asset.filename
            if not path.is_file() or path.stat().st_size != asset.size_bytes:
                raise ValueError("missing or incomplete archived asset")
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != asset.asset_id:
                    raise ValueError("archived asset checksum mismatch")
        return revision


def _preview_source(manifest: Manifest) -> dict:
    return {"ref": manifest.ref.model_dump(mode="json"), "content": manifest.content_sha256,
            "map": manifest.source_map_sha256, "layout": manifest.layout_sha256}


def _pdf_page(revision, page, rows, figures=None):
    layout = revision.layout
    segments = []
    for row in rows:
        segment = {"page": page, "kind": row.kind, "asset_ids": list(row.asset_ids),
                   "text": revision.content[row.content_start:row.content_end] if row.kind != "image" else ""}
        if row.figure_map_id:
            target = figures[row.figure_map_id] if figures is not None else None
            link = (FigureLink(source_map_id=target.source_map_id, locator=target.locator, asset_id=target.asset_ids[0])
                    if target is not None else revision.figure_link(row))
            segment["figure"] = link.model_dump(mode="json")
        segments.append(segment)
    return {"coverage": revision.manifest.coverage.pages[page - 1].model_dump(mode="json"),
            "layout": {"complete": layout.complete, "warning": layout.warning,
                       "regions": layout.pages[page - 1].model_dump(mode="json")["regions"]} if layout else None,
            "segments": segments}


def _write_pdf_preview(directory, revision):
    # Materialize a derived projection while the canonical archive is already
    # validated in memory. No image bytes or unrelated pages are read by the viewer.
    preview = directory / "preview-pages"
    preview.mkdir()
    by_page = [[] for _ in revision.manifest.coverage.pages]
    figures = {}
    for row in revision.source_map:
        by_page[row.locator.page - 1].append(row)
        if row.kind == "image":
            figures[row.source_map_id] = row
    digests = []
    for page, rows in enumerate(by_page, 1):
        data = json.dumps(_pdf_page(revision, page, rows, figures), ensure_ascii=False).encode("utf-8")
        (preview / f"{page}.json").write_bytes(data)
        digests.append(sha256(data))
    (preview / "index.json").write_text(
        json.dumps({"source": _preview_source(revision.manifest), "pages": digests}), encoding="utf-8",
    )


def _validate_projection(revision: Revision) -> None:
    m, body, rows = revision.manifest, revision.content, revision.source_map
    c = m.coverage
    asset_ids = {asset.asset_id for asset in m.assets}
    if any(asset.mime == EMF_MIME for asset in m.assets) and not (
        isinstance(m.input, (DocxInput, XlsxInput)) and m.parser.name == "weknora-office-builtin"
    ):
        raise ValueError("EMF attachments require a WeKnora Word or Excel revision")
    if len(asset_ids) != len(m.assets) or c.image_count != len(asset_ids):
        raise ValueError("invalid asset inventory")
    if isinstance(m.input, PdfInput) == isinstance(c, DocumentCoverage):
        raise ValueError("coverage unit disagrees with source format")
    if isinstance(c, DocumentCoverage):
        _validate_word(revision, c, asset_ids)
        return
    if m.parser.ocr_backend == "apple-vision" and m.parser.name != "library-native":
        raise ValueError("Apple Vision PDF OCR requires the native revision parser")
    if (len(c.pages) != c.total
            or any(p.page != n for n, p in enumerate(c.pages, 1))
            or c.partial != tuple(p.page for p in c.pages if p.status == "partial")
            or c.failed != tuple(p.page for p in c.pages if p.status == "failed")
            or c.processed != c.total - len(c.failed) or archive_status(c) != m.status
            or any(p.status != "parsed" and not p.warnings for p in c.pages)):
        raise ValueError("invalid page coverage")
    if any(page.engine in PDF_OCR_BACKENDS and (
            m.parser.ocr_backend != PDF_OCR_BACKENDS[page.engine] or page.status != "partial"
    ) for page in c.pages):
        raise ValueError("OCR page disagrees with its backend or review status")
    figure_pages = {p.page for p in c.pages if p.figure_only}
    image_only_pages = {p.page for p in c.pages if p.image_only}
    blank_pages = {p.page for p in c.pages if p.blank}
    if revision.layout and any(revision.layout.pages[n - 1].regions for n in blank_pages):
        raise ValueError("verified blank page cannot have layout regions")
    paddle_backend = PDF_OCR_BACKENDS["paddle_ocr"]
    if figure_pages and (m.parser.ocr_backend != paddle_backend or revision.layout is None
                         or revision.layout.versions.get("ocr_backend") != paddle_backend
                         or any(p.status != "partial" or p.engine != "none" for p in c.pages if p.figure_only)
                         or any(not revision.layout.pages[n - 1].is_figure_only() for n in figure_pages)):
        raise ValueError("figure page lacks its verified layout")
    if image_only_pages and (m.parser.ocr_backend != paddle_backend or revision.layout is None
                             or revision.layout.versions.get("ocr_backend") != paddle_backend
                             or image_only_pages & figure_pages
                             or any(p.status != "partial" or p.engine != "none" or "paddle_ocr_no_text" not in p.warnings
                                    for p in c.pages if p.image_only)):
        raise ValueError("image-only page lacks its empty OCR result")
    cursor = previous_page = 0
    ids: set[str] = set()
    image_refs: set[tuple[int, str]] = set()
    vision_refs: set[tuple[int, str]] = set()
    engines: dict[int, str] = {}
    image_rows: dict[str, SourceMapRow] = {}
    bound_figures: set[str] = set()
    verified_pairs = {}
    if (any(page.engine == "apple_vision" for page in c.pages) and revision.layout is not None
            and "ocr_backend" in revision.layout.versions):
        raise ValueError("Apple Vision OCR cannot claim OCR layout provenance")
    for row in rows:
        if not isinstance(row.locator, PdfLocator) or row.table_id is not None or row.kind == "table":
            raise ValueError("invalid PDF locator")
        page = row.locator.page
        start, end = row.content_start, row.content_end
        if (row.revision_id != m.revision_id or row.source_map_id in ids or page in blank_pages
                or not previous_page <= page <= c.total
                or not cursor <= start < end <= len(body) or body[cursor:start].strip()
                or not set(row.asset_ids) <= asset_ids):
            raise ValueError("invalid source-map identity or range")
        ids.add(row.source_map_id)
        cursor, previous_page = end, page
        if row.kind == "image":
            if row.figure_map_id or len(row.asset_ids) != 1 or body[start:end] != image_markdown(row.asset_ids[0]):
                raise ValueError("image markup does not match its asset")
            image_refs.add((page, row.asset_ids[0]))
            image_rows[row.source_map_id] = row
        else:
            if row.kind == "ocr":
                engine = c.pages[page - 1].engine
                if engine not in PDF_OCR_BACKENDS:
                    raise ValueError("OCR source row disagrees with page engine")
            else:
                engine = {"vision": "vision", "native": "text_layer"}[row.kind]
            text = body[start:end]
            if c.pages[page - 1].engine != engine or not text.strip():
                raise ValueError("mapped text disagrees with page coverage")
            if ASSET_SCHEME in text.lower():
                raise ValueError("only mapped images may use the Library asset URI scheme")
            engines[page] = engine
            if engine == "vision":
                if len(row.asset_ids) != 1 or not m.parser.vision_model:
                    raise ValueError("vision text must identify the model and its input image")
                vision_refs.add((page, row.asset_ids[0]))
            elif row.asset_ids:
                raise ValueError("non-vision text cannot claim a vision input")
            if engine == "apple_vision" and (row.locator.bbox is not None or row.figure_map_id is not None):
                raise ValueError("Apple Vision OCR text cannot claim layout evidence")
            if row.figure_map_id:
                target = image_rows.get(row.figure_map_id)
                if (engine != "paddle_ocr" or target is None or row.figure_map_id in bound_figures
                        or target.locator.page != page or target.locator.bbox is None or row.locator.bbox is None
                        or revision.layout is None):
                    raise ValueError("invalid OCR caption-to-figure link")
                regions = revision.layout.pages[page - 1].regions
                projection = revision.layout.versions.get("figure_projection")
                if projection is None:
                    # Existing revisions only recognized captions below a single crop.
                    valid = (under_figure(target.locator.bbox, row.locator.bbox)
                             and sum(r.kind in FIGURE_REGION_KINDS and r.bbox == target.locator.bbox
                                     for r in regions) == 1
                             and sum(r.kind in CAPTION_REGION_KINDS and r.bbox == row.locator.bbox
                                     and r.text.strip() == text for r in regions) == 1)
                elif projection == FIGURE_PROJECTION:
                    if page not in verified_pairs:
                        pairs = caption_pairs(regions)
                        if group := table_group(regions):
                            pairs[group[0]] = group[1]
                        verified_pairs[page] = pairs
                    caption = verified_pairs[page].get(target.locator.bbox)
                    valid = caption is not None and caption.bbox == row.locator.bbox and caption.text.strip() == text
                else:
                    raise ValueError("unknown caption-to-figure projection")
                if not valid:
                    raise ValueError("caption-to-figure link lacks layout evidence")
                bound_figures.add(target.source_map_id)
            elif row.locator.bbox is not None:
                raise ValueError("unlinked PDF text cannot claim a bounding box")
    if (body[cursor:].strip() or {asset_id for _, asset_id in image_refs} != asset_ids
            or not vision_refs <= image_refs or not (figure_pages | image_only_pages) <= {page for page, _ in image_refs}
            or set(engines) != {p.page for p in c.pages if p.status != "failed"
                                and not p.figure_only and not p.image_only and not p.blank}):
        raise ValueError("archive has unmapped content, assets, or coverage")
    if bound_figures != {mid for mid, row in image_rows.items() if row.locator.bbox is not None}:
        raise ValueError("unlinked PDF figure box")
    if any(not isinstance(t.locator, PdfLocator) or t.locator.page > c.total or t.locator.page in blank_pages
           or t.locator.bbox is not None
           for t in revision.tables):
        raise ValueError("invalid PDF table locator")


def _validate_word(rev: Revision, c: DocumentCoverage, asset_ids: set[str]) -> None:
    if rev.manifest.parser.ocr_backend == "apple-vision":
        raise ValueError("Apple Vision OCR is only supported for PDF revisions")
    tables = {t.table_id: t.locator for t in rev.tables}
    if (len(tables) != len(rev.tables) or rev.layout is not None or c.failed != (() if c.processed else (1,))
            or c.partial not in ((), (1,)) or (c.partial and not c.processed)
            or archive_status(c) != rev.manifest.status or (rev.manifest.status != "parsed" and not c.warnings)):
        raise ValueError("invalid DOCX coverage or inventory")
    cursor = 0
    mapped_assets, mapped_tables, ids = set(), set(), set()
    occurrences = set()
    ocr_sources = set()
    image_rows = {}
    bound_figures = set()
    captioned_figures = set()
    emf_assets = {asset.asset_id for asset in rev.manifest.assets if asset.mime == EMF_MIME}
    # Builtin Word grids describe the original physical table, not GFM slots.
    original_grids = {}
    if rev.manifest.parser.name == "weknora-office-builtin" and isinstance(rev.manifest.input, DocxInput):
        for table in rev.tables:
            loc = table.locator
            if (not isinstance(loc, OfficeLocator) or loc.format != "docx" or loc.table is None
                    or loc.row is not None or table.table_id != f"table-{loc.table}" or table.source != "native"):
                raise ValueError("invalid original Word grid reference")
            original_grids[loc.table] = table.grid
    for row in rev.source_map:
        loc = row.locator
        a, b = row.content_start, row.content_end
        if rev.manifest.parser.name in {"docling-office", "anydoc", "weknora-office-builtin"}:
            fmt = "docx" if isinstance(rev.manifest.input, DocxInput) else "pptx" if isinstance(rev.manifest.input, PptxInput) else "xlsx"
            valid = isinstance(loc, OfficeLocator) and loc.format == fmt
        else:
            valid = (isinstance(rev.manifest.input, DocxInput) and isinstance(loc, DocxLocator)
                     and (loc.paragraph is None) != (loc.table is None))
        if (not valid or row.revision_id != rev.manifest.revision_id or row.source_map_id in ids
                or not cursor <= a < b <= len(rev.content) or rev.content[cursor:a].strip()):
            raise ValueError("invalid DOCX source map")
        ids.add(row.source_map_id)
        fragment = rev.content[a:b]
        if isinstance(loc, OfficeLocator) and loc.row is not None and (grid := original_grids.get(loc.table)):
            if loc.row > grid.rows or loc.column > grid.cols:
                raise ValueError("Word cell location outside original grid")
        if row.figure_map_id is not None and row.kind not in {"native", "ocr"}:
            raise ValueError("invalid Office figure link")
        if row.kind == "image":
            if (len(row.asset_ids) != 1 or row.table_id is not None
                    or fragment != image_markdown(row.asset_ids[0], attachment=row.asset_ids[0] in emf_assets)):
                raise ValueError("invalid DOCX image reference")
            mapped_assets.update(row.asset_ids)
            occurrences.add((loc, row.asset_ids[0]))
            image_rows[row.source_map_id] = row
        elif row.kind == "ocr":
            if (rev.manifest.parser.name != "weknora-office-builtin" or not rev.manifest.parser.ocr_backend
                    or rev.manifest.status != "partial" or len(row.asset_ids) != 1 or row.table_id is not None
                    or row.asset_ids[0] in emf_assets or not fragment.strip()):
                raise ValueError("invalid Office OCR source")
            ocr_sources.add((loc, row.asset_ids[0]))
            if row.figure_map_id is not None:
                target = image_rows.get(row.figure_map_id)
                if (not isinstance(rev.manifest.input, DocxInput) or target is None
                        or row.figure_map_id in bound_figures or target.locator != loc
                        or target.asset_ids != row.asset_ids):
                    raise ValueError("invalid Office figure link")
                bound_figures.add(row.figure_map_id)
        elif row.kind == "table" and row.table_id and tables.get(row.table_id) == loc and not row.asset_ids:
            mapped_tables.add(row.table_id)
        elif row.kind != "native" or row.asset_ids or row.table_id is not None:
            raise ValueError("invalid DOCX content reference")
        elif row.figure_map_id is not None:
            target = image_rows.get(row.figure_map_id)
            if (rev.manifest.parser.name != "weknora-office-builtin" or not isinstance(rev.manifest.input, DocxInput)
                    or target is None or row.figure_map_id in captioned_figures
                    or not isinstance(loc, OfficeLocator) or loc.paragraph is None
                    or not isinstance(target.locator, OfficeLocator) or target.locator.paragraph != loc.paragraph - 1
                    or not fragment.strip()):
                raise ValueError("invalid native Word figure caption link")
            captioned_figures.add(row.figure_map_id)
        if row.kind != "image" and ASSET_SCHEME in fragment.lower():
            raise ValueError("reserved asset URI in DOCX source text")
        cursor = b
    if (rev.content[cursor:].strip() or mapped_assets != asset_ids or not ocr_sources <= occurrences
            or mapped_tables != set(tables)
            or bool(rev.source_map) != bool(c.processed)):
        raise ValueError("unmapped DOCX content, table, or asset")
