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
from zipfile import ZIP_DEFLATED, ZipFile

from ._anydoc_worker import MAX_OUTPUT, check_package
from ._weknora_office_worker import MAX_WORD_COPY
from ._weknora_worker import WEKNORA_COMMIT
from .anydoc_source import Original, norm
from .archive import ASSET_SCHEME, image_markdown, sha256
from .models import EMF_MIME, DocumentCoverage, ParserStamp, TableData
from .native import ParsedDocument
from .paddle_ocr import BACKEND, recognize_images
from .weknora_word_images import has_word_text, project_word_images

PARSER_NAME = "weknora-office-builtin"
XLSX_IMAGES_NO_TEXT = "xlsx_images_archived_no_text"
_WORD_EXCLUDED_MEDIA_MISSING = "word_excluded_header_footer_image_missing"
_OPC_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
PARSERS = {"docx": "Docx2Parser", "xlsx": "ExcelParser", "pptx": "MarkitdownParser"}
_SLIDE = re.compile(r"^<!-- Slide number: (\d+) -->[ \t]*$", re.M)
_IMG = re.compile(r"!\[[^\]\r\n]*\]\(([^\s)]+)(?:[ \t]+[^\r\n)]*)?\)")
_CELL = re.compile(r"(?:^|,)([A-Z]{1,3}): ")


def _word_with_null_side_image_unlinked(data):
    """Repair only the missing NULL image edge in a verified excluded story."""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.opc.packuri import PackURI
    from docx.oxml.ns import qn
    from lxml import etree

    def read_xml(package, part):
        return etree.fromstring(package.read(part), etree.XMLParser(resolve_entities=False, no_network=True))

    with ZipFile(io.BytesIO(data)) as package:
        names = set(package.namelist())
        required = {"_rels/.rels", "word/_rels/document.xml.rels", "word/document.xml"}
        if not required <= names or "word/NULL" in names:
            return data, set()
        roots = [rel for rel in read_xml(package, "_rels/.rels").iterchildren(_OPC_REL)
                 if rel.get("Type") == RT.OFFICE_DOCUMENT]
        if len(roots) != 1 or roots[0].get("TargetMode", "Internal") != "Internal" or not roots[0].get("Target"):
            return data, set()
        if PackURI.from_rel_ref("/", roots[0].get("Target")).membername != "word/document.xml":
            return data, set()
        main = read_xml(package, "word/document.xml")
        relationships = read_xml(package, "word/_rels/document.xml.rels")
        replacements = {}
        repaired_parts = set()
        for kind, reltype, tag in (("header", RT.HEADER, "hdr"), ("footer", RT.FOOTER, "ftr")):
            references = {node.get(qn("r:id")) for section in main.iter(qn("w:sectPr"))
                          for node in section.iterchildren(qn(f"w:{kind}Reference"))}
            for rel in relationships.iterchildren(_OPC_REL):
                rid, target = rel.get("Id"), rel.get("Target")
                if (not rid or rid not in references or rel.get("Type") != reltype
                        or rel.get("TargetMode", "Internal") != "Internal" or not target):
                    continue
                part = PackURI.from_rel_ref("/word", target)
                path = part.membername
                if (path in repaired_parts or not re.fullmatch(rf"word/{kind}[0-9]*\.xml", path)
                        or path not in names or part.rels_uri.membername not in names):
                    continue
                story = read_xml(package, path)
                if story.tag != qn(f"w:{tag}"):
                    continue
                image_refs = {node.get(qn("r:embed")) for node in story.iter(qn("a:blip"))}
                side_rels = read_xml(package, part.rels_uri.membername)
                for edge in list(side_rels.iterchildren(_OPC_REL)):
                    if (edge.get("Id") and edge.get("Id") in image_refs and edge.get("Type") == RT.IMAGE
                            and edge.get("TargetMode", "Internal") == "Internal" and edge.get("Target") == "NULL"):
                        side_rels.remove(edge)
                        replacements[part.rels_uri.membername] = etree.tostring(side_rels, encoding="UTF-8")
                        repaired_parts.add(path)
        if not replacements:
            return data, set()
        output = io.BytesIO()
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as copy:
            for item in package.infolist():
                path = item.filename
                copy.writestr(path, replacements[path] if path in replacements else package.read(item))
        return output.getvalue(), repaired_parts


def _word_without_headers_and_footers(data):
    """Build an in-memory parser copy; keep the immutable original for citations."""
    from docx import Document
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.opc.part import XmlPart
    from docx.oxml.ns import qn
    from lxml import etree

    repaired_parts = set()
    try:
        doc = Document(io.BytesIO(data))
    except KeyError as exc:
        if exc.args != ("There is no item named 'word/NULL' in the archive",):
            raise
        parser_copy, repaired_parts = _word_with_null_side_image_unlinked(data)
        if not repaired_parts:
            raise
        doc = Document(io.BytesIO(parser_copy))
    relationship_ids = [rid for rid, rel in doc.part.rels.items() if rel.reltype in (RT.HEADER, RT.FOOTER)]
    tags = {qn("w:headerReference"), qn("w:footerReference")}
    references = [node for section in doc.element.iter(qn("w:sectPr")) for node in section if node.tag in tags]
    if not relationship_ids and not references:
        return data, False
    side_images = {
        edge.target_part.partname
        for rid in relationship_ids if not doc.part.rels[rid].is_external
        for edge in doc.part.rels[rid].target_part.rels.values()
        if not edge.is_external and edge.reltype == RT.IMAGE
    }
    for node in references:
        node.getparent().remove(node)
    for rid in relationship_ids:
        del doc.part.rels[rid]
    if side_images:
        relationship_namespace = qn("r:id").split("}", 1)[0] + "}"
        deleted = (qn("w:del"), qn("w:moveFrom"))
        for part in list(doc.part.package.iter_parts()):
            edges = [rid for rid, rel in part.rels.items() if not rel.is_external and rel.reltype == RT.IMAGE
                     and rel.target_part.partname in side_images]
            if not edges or part.partname.ext != "xml":
                continue
            is_xml_part = isinstance(part, XmlPart)
            xml = part.element if is_xml_part else etree.fromstring(
                part.blob, etree.XMLParser(resolve_entities=False, no_network=True),
            )
            referenced = set()
            hidden = []
            for node in xml.iter():
                ids = {value for key, value in node.attrib.items() if key.startswith(relationship_namespace)
                       or key == "{urn:schemas-microsoft-com:office:office}relid"}.intersection(edges)
                if not ids:
                    continue
                if next(node.iterancestors(*deleted), None) is not None:
                    # Drop the hidden image reference even when a live use shares its rId.
                    hidden.append(node)
                else:
                    referenced.update(ids)
            for node in hidden:
                node.getparent().remove(node)
            if hidden and not is_xml_part:
                # Generic OPC parts (e.g. footnotes) store XML in their byte payload.
                part._blob = etree.tostring(xml, encoding="UTF-8", xml_declaration=True)
            for rid in edges:
                if rid not in referenced:
                    del part.rels[rid]
    # The writer follows remaining relationships, so header/footer-only assets
    # disappear while assets later needed by body/table/notes stay reachable.
    out = io.BytesIO()
    doc.save(out)
    if repaired_parts:
        # A part also reachable through a live, non-header relationship cannot be repaired this way.
        with ZipFile(out) as copy:
            if repaired_parts.intersection(copy.namelist()):
                raise ValueError("cannot exclude damaged Word header/footer from parser copy")
    return out.getvalue(), bool(repaired_parts)


def run_worker(data, fmt, python, checkout):
    if not python or not checkout:
        raise ValueError("WeKnora ingest requires PDF_REVISION_WEKNORA_PYTHON and PDF_REVISION_WEKNORA_SOURCE")
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}}
    worker = Path(__file__).with_name("_weknora_office_worker.py")
    # Keep the virtualenv's interpreter symlink so Python uses its pyvenv.cfg.
    result = subprocess.run([os.path.abspath(python), "-I", "-B", str(worker), str(Path(checkout).resolve()), fmt],
                            input=data, capture_output=True, timeout=120, env=env)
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


async def parse_weknora_office(data, *, document, filename, fmt, python, checkout, before_send, paddle=True):
    import asyncio

    if sha256(data) != document.sha256:
        raise ValueError("mismatched Office original")
    check_package(data, fmt)
    parser_input, damaged_side_image_omitted = (
        await asyncio.to_thread(_word_without_headers_and_footers, data) if fmt == "docx" else (data, False)
    )
    if len(parser_input) > MAX_WORD_COPY:
        raise ValueError("repacked Word input exceeds worker limit")
    input_sha = document.sha256 if parser_input is data else sha256(parser_input)
    out = await asyncio.to_thread(run_worker, parser_input, fmt, python, checkout)
    result, warnings = await asyncio.to_thread(
        _project, parser_input, document, filename, fmt, out, original_size=len(data), input_sha=input_sha,
    )
    if damaged_side_image_omitted:
        warnings.add(_WORD_EXCLUDED_MEDIA_MISSING)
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
    config = [fmt, out["versions"], backend]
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
