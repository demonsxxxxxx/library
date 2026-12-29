"""Offline worker for the actual WeKnora builtin OOXML dispatch."""
import base64
import hashlib
import io
import json
import sys
from importlib.metadata import version
from pathlib import Path
from zipfile import ZipFile

if __name__ == "__main__":
    # -I excludes the script directory; add only our adjacent, trusted modules.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from _anydoc_worker import MAX_EXPANDED, MAX_INPUT, MAX_OUTPUT, check_package
    from _weknora_worker import WEKNORA_COMMIT, _BLOBS, _load_modules
else:
    from ._anydoc_worker import MAX_EXPANDED, MAX_INPUT, MAX_OUTPUT, check_package
    from ._weknora_worker import WEKNORA_COMMIT, _BLOBS, _load_modules

_COMMON = {k: _BLOBS[k] for k in ("docreader.config", "docreader.models.document",
                                  "docreader.parser.base_parser", "docreader.parser.concurrency")}
_EXCEL = {
    "docreader.parser.archive_limits": "df56b032d16d361d7a5e669a9e3c8dc274a61848",
    "docreader.parser.office_process": "d7c021971fc48e916652cf1fb0a6a25c96cb0cd2",
    "docreader.parser.excel_convert": "fb40cf1568636ff18e826a1b9eb9c9528c827743",
    "docreader.parser.xlsx_merge": "0bebb1a1012b143e297c02c2e19aab8378ac3027",
    "docreader.parser.xlsx_repair": "039a5b38d6fe229b5a8c2dd06ca5f2d7cd5651d8",
}
_MARKDOWN = {
    "docreader.utils.endecode": "c1097dde24b9f47c22ad1f3a85ed9bc40bce9afa",
    "docreader.parser.chain_parser": "499c3627e785145f27b8db903d3ef004c5915769",
    "docreader.parser.docx_merge": "ec00062ec73f00cf44a6a40cf845d4f357b31cb5",
    "docreader.parser.markdown_parser": "995078bdd4e47305c2a1ff3ddb186b874e1ff4a8",
    "docreader.parser.ppt_convert": "8d5017ceb12a55e840ad8e45a0711b51c40b2060",
    "docreader.parser.pptx_media": "95a73f079efbf56f9701005f27cb7f24aa564046",
    "docreader.parser.csv_converter": "a13e3b624a67384e5f0f16e3d2606c3b87079345",
    "docreader.parser.pptx_converter": "19e1fcef7f7b48ec98b2b7eadb3947d6790c456a",
    "docreader.parser.markitdown_parser": "4b2dd297d3e1cd7e408bbd3e5b0d3bdead660944",
}
_WORD = {
    "docreader.parser.docx_parser": "07060a1394c60cadef58c498b96a4625ae77b2e3",
    "docreader.parser.docx2_parser": "872b3ef108227b849a7b25c16630514577c194bd",
}
# Only the private worker receives a repacked DOCX. Allow for the bounded
# uncompressed payload plus ZIP overhead; ingest still admits at most 16 MiB.
MAX_WORD_COPY = MAX_EXPANDED + 8 * 1024**2


def _offline(event, _args):
    if event.startswith("socket.") or event in {"subprocess.Popen", "os.system"}:
        raise PermissionError("Office docreader worker is offline")


def _compact_word_images(data, images):
    """Replace byte-identical converter payloads with content-addressed package references."""
    original_refs = {}
    inline = {}
    if not images:
        return inline, original_refs
    with ZipFile(io.BytesIO(data)) as package:
        originals = {hashlib.sha256(package.read(item)).hexdigest(): item for item in package.infolist()
                     if item.filename.startswith("word/media/") and not item.is_dir()}
        for path, encoded in images.items():
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                inline[path] = encoded
                continue
            digest = hashlib.sha256(raw).hexdigest()
            member = originals.get(digest)
            if member is not None and package.read(member) == raw:
                original_refs[path] = digest
            else:
                inline[path] = encoded
    return inline, original_refs


def read_office(checkout, fmt, data):
    """Shared DocReader dispatch for prepared, in-memory Office inputs."""
    limit = MAX_WORD_COPY if fmt == "docx" else MAX_INPUT
    check_package(data, fmt, max_input=limit)
    sys.addaudithook(_offline)
    modules = _COMMON | _EXCEL
    if fmt == "xlsx":
        name, cls = "excel_parser", "ExcelParser"
        modules |= {"docreader.parser.excel_parser": "4f80b4c85e30e31741d4c7334b99641bd4b4d36a"}
        deps = ("pandas", "openpyxl")
        options = {"xlsx_percent_as_text": True, "xlsx_first_row_as_header": False}
    else:
        modules |= _MARKDOWN
        name, cls = "markitdown_parser", "MarkitdownParser"
        deps = ("markitdown", "python-pptx" if fmt == "pptx" else "python-docx")
        options = {}
        if fmt == "docx":
            from docx.table import _Row

            if not hasattr(_Row, "grid_cols_before") or not hasattr(_Row, "grid_cols_after"):
                raise ImportError("WeKnora v0.9.3 needs python-docx row grid support")
            modules |= _WORD
            name, cls = "docx2_parser", "Docx2Parser"
    _load_modules(checkout, modules)
    parser = getattr(sys.modules[f"docreader.parser.{name}"], cls)
    out = parser(file_name=f"source.{fmt}", **options).parse(data)
    return out, cls, deps


def main(checkout, fmt):
    limit = MAX_WORD_COPY if fmt == "docx" else MAX_INPUT
    data = sys.stdin.buffer.read(limit + 1)
    out, cls, deps = read_office(checkout, fmt, data)
    payload = dict(fmt=fmt, parser=cls, commit=WEKNORA_COMMIT, sha256=hashlib.sha256(data).hexdigest(),
                   versions={n: version(n) for n in deps}, content=out.content,
                   source_blocks=out.source_blocks, images=out.images)
    if fmt == "docx":
        payload["images"], payload["original_image_refs"] = _compact_word_images(data, out.images)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_OUTPUT:
        raise ValueError("docreader Office result exceeds limit")
    sys.stdout.buffer.write(raw)


if __name__ == "__main__":
    try:
        if "--private" in sys.argv[3:]:
            from _weknora_worker import _private_only, private_scratch_policy

            sys.addaudithook(_private_only)
            with private_scratch_policy():
                main(Path(sys.argv[1]), sys.argv[2])
        else:
            main(Path(sys.argv[1]), sys.argv[2])
    except Exception as exc:
        # Do not emit contents or filenames from ingestion input.
        raise SystemExit(type(exc).__name__) from None
