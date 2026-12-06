"""Isolated PDFium and Vision worker; input and output are stdin/stdout only."""

from __future__ import annotations

import io
import json
import math
import sys

MAX_PDF_BYTES = 16 * 1024 * 1024
MAX_PAGES = 1_000
MAX_TEXT_CHARS = 120_000
MAX_RENDER_EDGE = 3_200
MAX_RENDER_PIXELS = 12_000_000
MAX_IMAGE_BYTES = 12 * 1024 * 1024


class _WorkerError(Exception):
    def __init__(self, code: str):
        self.code = code


def _write_response(value: dict[str, object]) -> None:
    sys.stdout.buffer.write(
        json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    )


def _render_jpeg(page) -> bytes:
    try:
        width, height = (float(value) for value in page.get_size())
    except (TypeError, ValueError, OverflowError) as exc:
        raise _WorkerError("page_too_large") from exc
    if (
        not math.isfinite(width)
        or not math.isfinite(height)
        or width <= 0
        or height <= 0
    ):
        raise _WorkerError("page_too_large")

    longest = max(width, height)
    area = width * height
    if not math.isfinite(area) or area <= 0:
        raise _WorkerError("page_too_large")
    # PDFium rounds raster dimensions up. Leave a pixel for floating-point
    # rounding on fractional page sizes at the render limit.
    scale = min((MAX_RENDER_EDGE - 1) / longest, math.sqrt(MAX_RENDER_PIXELS / area))
    if not math.isfinite(scale) or scale <= 0:
        raise _WorkerError("page_too_large")

    if scale < 0.001:
        raise _WorkerError("page_too_large")

    bitmap = page.render(scale=scale)
    try:
        image = bitmap.to_pil().convert("RGB")
        try:
            if image.width > MAX_RENDER_EDGE or image.height > MAX_RENDER_EDGE:
                raise _WorkerError("page_too_large")
            if image.width * image.height > MAX_RENDER_PIXELS:
                raise _WorkerError("page_too_large")
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=93)
            encoded = output.getvalue()
            if not encoded or len(encoded) > MAX_IMAGE_BYTES:
                raise _WorkerError("page_too_large")
            return encoded
        finally:
            image.close()
    finally:
        bitmap.close()


def _recognize(jpeg: bytes) -> str:
    try:
        import Vision
        from Foundation import NSData
    except ImportError as exc:
        raise _WorkerError("backend_unavailable") from exc

    request = Vision.VNRecognizeTextRequest.alloc().init()
    try:
        supported, error = request.supportedRecognitionLanguagesAndReturnError_(None)
    except Exception as exc:
        raise _WorkerError("backend_unavailable") from exc
    if error is not None:
        raise _WorkerError("backend_unavailable")
    available = set(supported or ())
    languages = [language for language in ("zh-Hans", "zh-Hant", "en-US")
                 if language in available]
    if "en-US" not in languages or not any(language.startswith("zh-") for language in languages):
        raise _WorkerError("backend_unavailable")

    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setRecognitionLanguages_(languages)
    request.setAutomaticallyDetectsLanguage_(False)
    request.setUsesLanguageCorrection_(False)
    request.setMinimumTextHeight_(0.003)

    image_data = NSData.dataWithBytes_length_(jpeg, len(jpeg))
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(image_data, None)
    try:
        succeeded, error = handler.performRequests_error_([request], None)
    except Exception as exc:
        raise _WorkerError("backend_failed") from exc
    if error is not None or not succeeded:
        raise _WorkerError("backend_failed")

    lines = []
    text_length = 0
    for observation in request.results() or ():
        candidates = observation.topCandidates_(1)
        if candidates:
            line = candidates[0].string()
            if line:
                lines.append(line)
                text_length += len(line) + 1
                if text_length > MAX_TEXT_CHARS:
                    raise _WorkerError("output_too_large")
    return "\n".join(lines)


def _run(page_number: int) -> dict[str, object]:
    import pypdfium2 as pdfium

    pdf = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
    if len(pdf) > MAX_PDF_BYTES:
        raise _WorkerError("input_too_large")
    if not pdf:
        raise _WorkerError("invalid_pdf")

    try:
        document = pdfium.PdfDocument(pdf)
    except Exception as exc:
        raise _WorkerError("invalid_pdf") from exc
    try:
        page_count = len(document)
        if page_count < 1:
            raise _WorkerError("invalid_pdf")
        if page_count > MAX_PAGES:
            raise _WorkerError("too_many_pages")
        if page_number > page_count:
            raise _WorkerError("page_out_of_range")

        page = document[page_number - 1]
        try:
            text_page = page.get_textpage()
            try:
                native_text = text_page.get_text_bounded()
            finally:
                text_page.close()
            if native_text.strip():
                if len(native_text) > MAX_TEXT_CHARS:
                    raise _WorkerError("output_too_large")
                return {"kind": "native", "text": native_text}

            image = _render_jpeg(page)
            text = _recognize(image)
            if len(text) > MAX_TEXT_CHARS:
                raise _WorkerError("output_too_large")
            return {"kind": "ocr", "text": text}
        finally:
            page.close()
    finally:
        document.close()


def main() -> None:
    try:
        if len(sys.argv) != 2:
            raise _WorkerError("backend_failed")
        try:
            page_number = int(sys.argv[1])
        except ValueError as exc:
            raise _WorkerError("invalid_page") from exc
        if page_number < 1:
            raise _WorkerError("invalid_page")
        result = _run(page_number)
    except _WorkerError as exc:
        result = {"error": exc.code}
    except ImportError:
        result = {"error": "backend_unavailable"}
    except Exception:
        result = {"error": "backend_failed"}
    _write_response(result)


if __name__ == "__main__":
    main()
