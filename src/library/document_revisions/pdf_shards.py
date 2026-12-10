"""Extract standalone PDF page ranges from a local, seekable original."""

import ctypes
import json
import subprocess
import sys
from pathlib import Path
from typing import BinaryIO


class PdfShardTooLarge(ValueError):
    """A single physical page cannot fit the configured shard byte limit."""


def _run(*args: str) -> int | list[int]:
    # PDFium is not thread-safe. Library also renders pages in other worker
    # threads, so run the splitter in its own process, not under a local lock.
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).absolute()), *args],
            capture_output=True, timeout=180, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("PDF page extraction timed out") from exc
    if proc.returncode:
        raise ValueError(f"PDF page extraction worker failed (exit {proc.returncode})")
    result = json.loads(proc.stdout)
    if isinstance(result, dict):
        if result.get("kind") == "single_page_too_large":
            raise PdfShardTooLarge(result["error"])
        if result.get("kind") == "encrypted":
            from .encrypted_input import EncryptedDocument

            raise EncryptedDocument("encrypted_document_skipped")
        raise ValueError(result["error"])
    return result


def count_pdf_pages(path: Path) -> int:
    """Count physical pages without reading the original into Python memory."""
    total = _run("count", str(path.absolute()))
    if not isinstance(total, int) or total < 1:
        raise ValueError("invalid PDF page count")
    return total


def make_pdf_shard(
    source: Path, output: Path, *, first: int, last: int, max_bytes: int,
) -> tuple[int, int]:
    """Write a new PDF; return its actual inclusive end page and byte count.

    Page numbers are one-based. An oversized candidate is halved until it
    fits. An oversized single page raises PdfShardTooLarge and leaves no output.
    """
    if not 1 <= first <= last or max_bytes < 1:
        raise ValueError("invalid PDF shard range or byte budget")
    # Reserve output exclusively. Failure cleanup only removes our own file.
    output.touch(exist_ok=False)
    try:
        result = _run(
            "split", str(source.absolute()), str(output.absolute()),
            str(first), str(last), str(max_bytes),
        )
        if not isinstance(result, list) or len(result) != 2:
            raise ValueError("invalid PDF shard result")
        end, size = result
        if not first <= end <= last or not 0 < size <= max_bytes or output.stat().st_size != size:
            raise ValueError("PDF shard result disagrees with its range or size")
        return end, size
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def _save_within_budget(document, stream: BinaryIO, max_bytes: int) -> int | None:
    """Stop PDFium's disk writer at the measured byte limit."""
    from pypdfium2 import raw

    size_written = 0
    oversized = False
    write_error: OSError | None = None
    writer = raw.FPDF_FILEWRITE(version=1)

    @type(writer.WriteBlock)
    def write(_self, data, size):
        nonlocal size_written, oversized, write_error
        if oversized or write_error is not None:
            return 0
        if size_written + size > max_bytes:
            oversized = True
            return 0
        try:
            if stream.write((ctypes.c_ubyte * size).from_address(data)) != size:
                raise OSError("short PDF shard write")
        except OSError as exc:
            write_error = exc
            return 0
        size_written += size
        return 1

    writer.WriteBlock = write
    saved = raw.FPDF_SaveAsCopy(document, ctypes.byref(writer), 0)
    if write_error is not None:
        raise write_error
    if oversized:
        return None
    if not saved or not size_written:
        raise ValueError("PDFium could not save the extracted page range")
    return size_written


def _main() -> None:
    import pypdfium2 as pdfium
    from pypdfium2 import raw

    mode, source, *args = sys.argv[1:]
    try:
        # Pass a path, not bytes or a Python callback stream. PDFium opens the
        # file by name and can seek it natively; the callback's m_FileLen is
        # only 32 bits on Windows.
        with pdfium.PdfDocument(Path(source)) as original:
            # PDFium can open some encrypted files without a password. Do not
            # reconstruct a new, unencrypted PDF from any of them.
            if raw.FPDF_GetSecurityHandlerRevision(original) != -1:
                result = {"kind": "encrypted"}
            elif mode == "count":
                result = len(original)
            else:
                output, first_arg, last_arg, bytes_arg = args
                first, end, max_bytes = int(first_arg), int(last_arg), int(bytes_arg)
                if end > len(original):
                    raise ValueError(f"PDF physical page {end} is out of range")
                with Path(output).open("r+b", buffering=0) as stream:
                    while True:
                        stream.seek(0)
                        stream.truncate()
                        with pdfium.PdfDocument.new() as shard:
                            shard.import_pages(original, pages=list(range(first - 1, end)))
                            size = _save_within_budget(shard, stream, max_bytes)
                        if size is not None:
                            result = [end, size]
                            break
                        if end == first:
                            raise PdfShardTooLarge(f"PDF physical page {first} exceeds {max_bytes} bytes")
                        end = (first + end) // 2
    except PdfShardTooLarge as exc:
        result = {"kind": "single_page_too_large", "error": str(exc)}
    except (OSError, ValueError, pdfium.PdfiumError) as exc:
        if isinstance(exc, pdfium.PdfiumError) and exc.err_code == raw.FPDF_ERR_PASSWORD:
            result = {"kind": "encrypted"}
        else:
            result = {"error": str(exc)}
    print(json.dumps(result))


if __name__ == "__main__":
    _main()
