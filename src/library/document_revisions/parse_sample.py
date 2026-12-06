"""Parse a small, deterministic local sample of PDF and DOCX files.

The pilot writes a local revision archive. On macOS it also reads missing PDF
text layers with offline Apple Vision.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .archive import RevisionArchive
from .local_pdf_ocr import BACKEND as LOCAL_OCR_BACKEND
from .models import Coverage, DocxLocator, DocumentRef, PdfLocator
from .native import parse_native

FORMATS = ("docx", "pdf")
DEFAULT_SEED = 20261206
DEFAULT_PER_FORMAT = 3
MAX_PER_FORMAT = 10
MAX_SOURCE_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class Candidate:
    path: Path
    relative_path: str
    size_bytes: int


def _natural_key(value: str) -> tuple[tuple[tuple[int, object], ...], str]:
    """Sort paths naturally, with case-insensitive text and numeric runs."""
    parts = re.split(r"([0-9]+)", value)
    return (tuple((1, int(part)) if part.isdigit() else (0, part.casefold()) for part in parts), value)


def _raise_walk_error(error: OSError) -> None:
    raise error


def _discover(source_root: Path) -> dict[str, list[Candidate]]:
    found: dict[str, list[Candidate]] = {fmt: [] for fmt in FORMATS}
    for current, directories, filenames in os.walk(source_root, topdown=True, followlinks=False,
                                                    onerror=_raise_walk_error):
        parent = Path(current)
        directories[:] = sorted((name for name in directories if not (parent / name).is_symlink()),
                                key=_natural_key)
        for filename in filenames:
            path = parent / filename
            if path.is_symlink():
                continue
            fmt = path.suffix.removeprefix(".").casefold()
            if fmt not in found:
                continue
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                found[fmt].append(Candidate(
                    path=path,
                    relative_path=path.relative_to(source_root).as_posix(),
                    size_bytes=info.st_size,
                ))
    for candidates in found.values():
        candidates.sort(key=lambda item: _natural_key(item.relative_path))
    return found


def _format_seed(seed: int, fmt: str) -> int:
    material = f"library-native-sample-v1:{seed}:{fmt}".encode("ascii")
    return int.from_bytes(hashlib.sha256(material).digest()[:8], "big")


def _select(candidates: list[Candidate], *, limit: int, seed: int) -> list[Candidate]:
    rng = random.Random(seed)
    selected = rng.sample(candidates, min(limit, len(candidates)))
    return sorted(selected, key=lambda item: _natural_key(item.relative_path))


def _base_result(candidate: Candidate, fmt: str) -> dict[str, Any]:
    return {
        "relative_path": candidate.relative_path,
        "format": fmt,
        "source_size_bytes": candidate.size_bytes,
        "source_sha256": None,
        "result": "failed",
        "reason": None,
        "error_type": None,
        "read_back": False,
        "revision_ref": None,
        "archive_relative_path": None,
        "coverage": None,
        "mapped_locations": None,
    }


def _read_candidate(candidate: Candidate) -> tuple[bytes | None, int, str | None]:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(candidate.path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None, info.st_size, "source_changed_not_regular_file"
        if info.st_size > MAX_SOURCE_BYTES:
            return None, info.st_size, "source_too_large"
        data = stream.read(MAX_SOURCE_BYTES + 1)
        after = os.fstat(stream.fileno())
        if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (info.st_size, info.st_mtime_ns, info.st_ctime_ns):
            return None, after.st_size, "source_changed_during_read"
    if len(data) > MAX_SOURCE_BYTES:
        return None, len(data), "source_too_large"
    return data, len(data), None


def _mapped_locations(revision) -> dict[str, Any]:
    coverage = revision.manifest.coverage
    if isinstance(coverage, Coverage):
        counts: dict[int, int] = {}
        for row in revision.source_map:
            if isinstance(row.locator, PdfLocator):
                counts[row.locator.page] = counts.get(row.locator.page, 0) + 1
        return {
            "units": "page",
            "pages": [{"page": page.page, "source_map_rows": counts.get(page.page, 0)}
                      for page in coverage.pages],
        }
    paragraphs = sorted({row.locator.paragraph for row in revision.source_map
                         if isinstance(row.locator, DocxLocator) and row.locator.paragraph is not None})
    tables = sorted({row.locator.table for row in revision.source_map
                     if isinstance(row.locator, DocxLocator) and row.locator.table is not None})
    return {
        "units": "paragraph_or_table",
        "paragraph_ordinals": paragraphs,
        "table_ordinals": tables,
    }


def _process(candidate: Candidate, fmt: str, archive: RevisionArchive, *, pdf_ocr: bool) -> dict[str, Any]:
    result = _base_result(candidate, fmt)
    try:
        data, size_bytes, read_reason = _read_candidate(candidate)
    except OSError as exc:
        result["reason"] = "source_read_error"
        result["error_type"] = type(exc).__name__
        return result

    result["source_size_bytes"] = size_bytes
    if read_reason is not None:
        result["reason"] = read_reason
        return result
    assert data is not None
    digest = hashlib.sha256(data).hexdigest()
    result["source_sha256"] = digest
    if not data:
        result["reason"] = "source_empty"
        return result

    # A byte-identical copy in another folder has a distinct source placement.
    placement = hashlib.sha256(os.fsencode(candidate.relative_path)).hexdigest()
    document = DocumentRef(file_id=f"pilot-{digest}", entry_id=f"pilot-{placement}", sha256=digest)
    try:
        parsed = parse_native(data, document=document, filename=candidate.path.name, format=fmt,
                              pdf_ocr=pdf_ocr and fmt == "pdf")
    except Exception as exc:
        result["reason"] = "native_parse_error"
        result["error_type"] = type(exc).__name__
        return result

    try:
        ref = parsed.publish(archive)
    except Exception as exc:
        result["reason"] = "revision_publish_error"
        result["error_type"] = type(exc).__name__
        return result

    result["revision_ref"] = ref.model_dump(mode="json")
    result["archive_relative_path"] = f"document-revisions/{ref.revision_id}"
    try:
        revision = archive.read(ref, allowed={ref})
    except Exception as exc:
        result["reason"] = "revision_readback_error"
        result["error_type"] = type(exc).__name__
        return result

    result["read_back"] = True
    result["result"] = revision.manifest.status
    result["coverage"] = revision.manifest.coverage.model_dump(mode="json")
    result["mapped_locations"] = _mapped_locations(revision)
    if revision.manifest.status == "partial":
        result["reason"] = "coverage_partial"
    elif revision.manifest.status == "failed":
        result["reason"] = "coverage_failed"
    return result


def _paths(source: str | Path, output: str | Path) -> tuple[Path, Path]:
    source_arg = Path(source).expanduser()
    if source_arg.is_symlink():
        raise ValueError("source directory must not be a symbolic link")
    source_root = source_arg.resolve(strict=True)
    if not source_root.is_dir():
        raise ValueError("source must be a directory")

    output_arg = Path(output).expanduser()
    if output_arg.exists() or output_arg.is_symlink():
        raise FileExistsError("output path already exists")
    output_root = output_arg.resolve(strict=False)
    if (output_root == source_root or source_root in output_root.parents
            or output_root in source_root.parents):
        raise ValueError("source and output directories must be separate")
    return source_root, output_root


def run_sample(source: str | Path, output: str | Path, *, per_format: int = DEFAULT_PER_FORMAT,
               seed: int = DEFAULT_SEED, pdf_ocr: bool | None = None) -> dict[str, Any]:
    """Run the bounded native parser sample and write ``report.json``."""
    if not 1 <= per_format <= MAX_PER_FORMAT:
        raise ValueError(f"per-format must be between 1 and {MAX_PER_FORMAT}")
    if pdf_ocr is None:
        pdf_ocr = sys.platform == "darwin"
    if pdf_ocr and sys.platform != "darwin":
        raise ValueError("the local Apple Vision PDF OCR backend requires macOS")
    source_root, output_root = _paths(source, output)
    candidates = _discover(source_root)
    selected: dict[str, list[Candidate]] = {}
    format_seeds: dict[str, int] = {}
    for fmt in FORMATS:
        format_seeds[fmt] = _format_seed(seed, fmt)
        selected[fmt] = _select(candidates[fmt], limit=per_format, seed=format_seeds[fmt])

    output_root.mkdir(mode=0o700, parents=True, exist_ok=False)
    archive = RevisionArchive(output_root)
    results = [
        _process(candidate, fmt, archive, pdf_ocr=pdf_ocr)
        for fmt in FORMATS
        for candidate in selected[fmt]
    ]
    report = {
        "schema_version": 1,
        "parser": "library-native",
        "mode": "local_only",
        "pdf_ocr_backend": LOCAL_OCR_BACKEND if pdf_ocr else None,
        "sampling": {
            "algorithm": "python_random_sample_v1",
            "seed": seed,
            "per_format_limit": per_format,
            "max_source_bytes": MAX_SOURCE_BYTES,
            "formats": {
                fmt: {
                    "seed": format_seeds[fmt],
                    "candidate_count": len(candidates[fmt]),
                    "selected_count": len(selected[fmt]),
                }
                for fmt in FORMATS
            },
        },
        "results": results,
    }
    report_path = output_root / "report.json"
    with report_path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Parse a small local PDF/DOCX sample into revisions.")
    parser.add_argument("source_dir", type=Path, help="local directory to scan")
    parser.add_argument("--output", type=Path, required=True, help="new, separate output directory")
    parser.add_argument("--per-format", type=int, default=DEFAULT_PER_FORMAT,
                        help=f"random sample limit for each format (1-{MAX_PER_FORMAT})")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="fixed sampling seed")
    parser.add_argument("--pdf-ocr", action=argparse.BooleanOptionalAction, default=None,
                        help="use local Apple Vision for PDF pages missing text (default on macOS)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        report = run_sample(args.source_dir, args.output, per_format=args.per_format, seed=args.seed,
                            pdf_ocr=args.pdf_ocr)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    total = len(report["results"])
    print(f"Wrote report.json with {total} sampled files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
