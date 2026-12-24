"""Project docreader Office output onto independently checked source locations."""
from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from zipfile import ZipFile

from ._anydoc_worker import MAX_INPUT, MAX_OUTPUT, check_package
from ._weknora_office_worker import MAX_WORD_COPY
from ._weknora_worker import WEKNORA_COMMIT
from .anydoc_source import Original, norm
from .archive import ASSET_SCHEME, image_markdown, sha256
from .models import EMF_MIME, DocumentCoverage, ParserStamp, TableData
from .native import ParsedDocument
from .paddle_ocr import BACKEND, recognize_images
from .weknora_word_images import has_word_text, project_word_images
from .word_body import word_without_headers_and_footers

PARSER_NAME = "weknora-office-builtin"
XLSX_IMAGES_NO_TEXT = "xlsx_images_archived_no_text"
_WORD_EXCLUDED_MEDIA_MISSING = "word_excluded_header_footer_image_missing"
PARSERS = {"docx": "Docx2Parser", "xlsx": "ExcelParser", "pptx": "MarkitdownParser"}
_SLIDE = re.compile(r"^<!-- Slide number: (\d+) -->[ \t]*$", re.M)
_IMG = re.compile(r"!\[[^\]\r\n]*\]\(([^\s)]+)(?:[ \t]+[^\r\n)]*)?\)")
_CELL = re.compile(r"(?:^|,)([A-Z]{1,3}): ")


def run_worker(data, fmt, python, checkout, private=False):
    if not python or not checkout:
        raise ValueError("WeKnora ingest requires PDF_REVISION_WEKNORA_PYTHON and PDF_REVISION_WEKNORA_SOURCE")
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}}
    worker = Path(__file__).with_name("_weknora_office_worker.py")
    # Keep the virtualenv's interpreter symlink so Python uses its pyvenv.cfg.
    args = [os.path.abspath(python), "-I", "-B", str(worker), str(Path(checkout).resolve()), fmt]
    if private:
        args.append("--private")
    result = subprocess.run(args, input=data, capture_output=True, timeout=120, env=env)
    if result.returncode or len(result.stdout) > MAX_OUTPUT:
        reason = result.stderr.decode("ascii", "ignore").strip()
        raise ValueError("docreader Office failed: " + (reason if re.fullmatch(r"[A-Za-z]{1,48}", reason) else "worker_error"))
    return json.loads(result.stdout)


def _excel(result, source, text, blocks):
    end = 0
    for block in blocks:
        a, b, loc = block["start"], block["end"], block["locator"]
        row, sheet = loc.get("row_start"), loc.get("sheet")
        if (not 0 <= end <= a < b <= len(text) or text[end:a].strip()
                or loc.get("type") != "sheet" or type(row) is not int or not 1 <= row <= 1048576
                or row != loc.get("row_end") or not isinstance(sheet, str)):
            raise ValueError("invalid docreader worksheet range")
        fragment = text[a:b]
        fields = list(_CELL.finditer(fragment))
        # Do not infer hidden sheets or force a cell assignment for a display mismatch.
        verified = []
        for i, match in enumerate(fields):
            stop = fields[i + 1].start() if i + 1 < len(fields) else len(fragment.rstrip("\r\n"))
            addr = f"{match[1]}{row}"
            if norm(fragment[match.end():stop]) == norm(source.sheet_values.get((sheet, addr), "\x00")):
                verified.append((match.end(), stop, source.loc(sheet=sheet, cell=addr)))
        coarse = source.loc(sheet=sheet, sheet_row=row) if verified else source.document
        if len(verified) != len(fields) or not verified:
            source.warnings.add("office_cell_address_not_verified")
        result.add(text[end:a], source.document)
        cursor = 0
        for start, stop, position in verified:
            result.add(fragment[cursor:start], coarse)
            result.add(fragment[start:stop], position)
            cursor = stop
        result.add(fragment[cursor:], coarse)
        end = b
    if text[end:].strip():
        source.warnings.add("office_cell_address_not_verified")
    result.add(text[end:], source.document)


def _slides(result, source, text):
    markers = list(_SLIDE.finditer(text))
    # Ambiguous numbering (for example literal HTML comments in a slide) earns no slide guess.
    if [int(m[1]) for m in markers] != list(range(1, source.slide_count + 1)):
        source.warnings.add("office_slide_address_not_verified")
        result.add(_SLIDE.sub("", text), source.document)
        return
    result.add(text[:markers[0].start()] if markers else text, source.document)
    for i, marker in enumerate(markers):
        end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
        slide = source.loc(slide=int(marker[1]))
        # The comment identifies the original slide; it is not searchable slide text.
        for line in text[marker.end():end].splitlines(keepends=True):
            loc = source.text.get(norm(re.sub(r"^#{1,6}\s+", "", line)))
            result.add(line, loc if loc is not None and loc.slide == slide.slide else slide)


def _project(data, document, filename, fmt, out, *, original_size, input_sha):
    if ((out.get("fmt"), out.get("parser"), out.get("commit"), out.get("sha256"))
            != (fmt, PARSERS[fmt], WEKNORA_COMMIT, input_sha)):
        raise ValueError("invalid docreader Office output identity")
    source = Original(fmt, data, record_sheet_values=fmt == "xlsx", locate_textboxes=fmt == "docx",
                      word_image_locations=fmt == "docx", word_table_grids=fmt == "docx", word_stories=fmt == "docx")
    source.warnings.add("document_completeness_not_certified")
    result = ParsedDocument(document, filename, original_size, fmt, separator="")
    content = out["content"]
    if ASSET_SCHEME in content.lower() or "\x00" in content:
        raise ValueError("invalid docreader Office content")
    if fmt == "docx":
        project_word_images(result, source, data, content, out["images"], out.get("original_image_refs", {}))
        mapped = {row.locator for row in result.rows if row.kind == "native"}
        for loc, value in source.word_story_fragments.items():
            if loc not in mapped:
                result.add("\n\n", loc)
                result.add(value, loc)
        for number, grid in source.word_grids.items():
            locator = source.loc(table=number)
            table_id = f"table-{number}"
            result.tables.append(TableData(table_id=table_id, locator=locator, source="native", grid=grid))
            # Keep the parser body and image offsets unchanged. The existing
            # archive contract requires one mapped reference per table.
            result.add(f"\n\n<!-- {table_id} -->", locator, "table", table=table_id)
        return result, source.warnings
    # Preserve Excel offsets. Other Office formats have no authoritative byte ranges.
    if fmt != "xlsx":
        content = _IMG.sub("", content)
    if fmt == "xlsx":
        _excel(result, source, content, out["source_blocks"])
    else:
        _slides(result, source, content)

    prefix = {"docx": "word", "xlsx": "xl", "pptx": "ppt"}[fmt] + "/media/"
    locations = defaultdict(set)
    for name, loc in source.images:
        locations[name].add(loc)
    seen = set()

    def add_image(blob, loc, *, original_emf=False):
        key = sha256(blob), loc
        if key not in seen:
            result.add("\n\n", loc)
            if original_emf:
                asset = result.store_office_emf(blob)
                if asset is not None:
                    result.add(image_markdown(asset, attachment=True), loc, "image", asset=asset)
                    seen.add(key)
                    return
            elif result.image(blob, loc):
                seen.add(key)
                return
            source.warnings.add("unsupported_media_kept_in_original")

    with ZipFile(io.BytesIO(data)) as package:
        for path in package.namelist():
            if not path.startswith(prefix) or path.endswith("/"):
                continue
            if not locations[path]:
                source.warnings.add("image_occurrence_not_verified")
            for loc in sorted(locations[path] or {source.document}, key=lambda item: item.model_dump_json()):
                add_image(package.read(path), loc, original_emf=fmt == "xlsx" and path.lower().endswith(".emf"))
    original_ids = {key[0] for key in seen}
    for blob in out["images"].values():
        try:
            raw = base64.b64decode(blob, validate=True)
        except (TypeError, ValueError):
            source.warnings.add("docreader_image_invalid")
            continue
        if sha256(raw) not in original_ids:
            source.warnings.add("image_occurrence_not_verified")
            add_image(raw, source.document)
    return result, source.warnings


def office_ocr_enabled(fmt, paddle):
    # Word pictures are evidence, not an input to OCR. Keep the existing policy for other Office formats.
    return fmt != "docx" and paddle


def project_office(data, *, document, filename, fmt, python, checkout, max_input=MAX_INPUT, private=False):
    """Produce verified native Office evidence without storage, OCR or model calls."""
    if sha256(data) != document.sha256:
        raise ValueError("mismatched Office original")
    check_package(data, fmt, max_input=max_input)
    parser_input, damaged_side_image_omitted = (
        word_without_headers_and_footers(data) if fmt == "docx" else (data, False)
    )
    if len(parser_input) > MAX_WORD_COPY:
        raise ValueError("repacked Word input exceeds worker limit")
    input_sha = document.sha256 if parser_input is data else sha256(parser_input)
    out = run_worker(parser_input, fmt, python, checkout, private)
    result, warnings = _project(
        parser_input, document, filename, fmt, out, original_size=len(data), input_sha=input_sha,
    )
    if damaged_side_image_omitted:
        warnings.add(_WORD_EXCLUDED_MEDIA_MISSING)
    return result, warnings, out.get("versions")


async def parse_weknora_office(data, *, document, filename, fmt, python, checkout, before_send, paddle=True):
    import asyncio

    result, warnings, versions = await asyncio.to_thread(
        project_office, data, document=document, filename=filename, fmt=fmt, python=python, checkout=checkout,
    )
    if fmt == "docx":
        native = has_word_text(result)
    else:
        native = any(r.kind == "native" and part.strip() for r, part in zip(result.rows, result.fragments, strict=True))
    use_paddle = office_ocr_enabled(fmt, paddle)
    ocr_assets = {key: blob for key, blob in result.assets.items() if result.inventory[key].mime != EMF_MIME}
    if len(ocr_assets) != len(result.assets) and fmt == "xlsx":
        warnings.add("xlsx_emf_not_transcribed")
    reports = {}
    if use_paddle and ocr_assets:
        reports = await recognize_images(ocr_assets, before_send=before_send)
        if reports.keys() != ocr_assets.keys():
            raise ValueError("Office OCR result does not cover its request")
        for row in list(result.rows):
            if row.kind != "image" or row.asset_ids[0] not in ocr_assets:
                continue
            report = reports[row.asset_ids[0]]
            warnings.update(report.warnings)
            if report.text:
                warnings.add("paddle_ocr_needs_review")
                result.add("\n\n", row.locator)
                result.add(report.text, row.locator, "ocr", asset=row.asset_ids[0])
    elif fmt != "docx" and result.assets:
        warnings.add("images_not_transcribed")
    has_ocr = any(r.kind == "ocr" for r in result.rows)
    if not (native or has_ocr):
        # Keep image evidence even when recognition legitimately returns no text.
        # A missing, invalid or failed recognition result is not an empty result.
        image_only = fmt == "xlsx" and bool(result.assets) and all(
            r.layout is not None and "paddle_ocr_no_text" in r.warnings
            and "paddle_ocr_layout_missing_or_invalid" not in r.warnings
            for r in reports.values()
        )
        if not image_only:
            raise ValueError("docreader produced no readable Office text")
        warnings.add(XLSX_IMAGES_NO_TEXT)
    backend = BACKEND if use_paddle else None
    if not isinstance(versions, dict):
        raise ValueError("missing docreader Office runtime versions")
    config = [fmt, versions, backend]
    if XLSX_IMAGES_NO_TEXT in warnings:
        config.append("xlsx-images-metadata-summary-v1")
    if fmt == "docx":
        config.extend(("inline-images-v2-original-media-digest", "original-table-grids-v1",
                       "word-footnotes-no-headers-footers-v3-omit-missing-side-image",
                       "word-original-figure-captions-no-ocr-v1"))
    result.parser_stamp = ParserStamp(name=PARSER_NAME, version=WEKNORA_COMMIT, ocr_backend=backend,
        route="mixed" if native and has_ocr else "ocr" if has_ocr else "text",
        config_digest=sha256(json.dumps(config, sort_keys=True).encode()))
    result.coverage = DocumentCoverage(processed=1, partial=(1,), image_count=len(result.assets),
                                       warnings=tuple(sorted(warnings)))
    return result
