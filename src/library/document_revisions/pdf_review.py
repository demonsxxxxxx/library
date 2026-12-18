"""Operator-confirmed PDF page dispositions, independent of parser evidence."""
from collections.abc import Collection, Iterable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .archive import RevisionArchive, _archive_path
from .models import Coverage, PageNumber, RevisionRef


class _Review(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    ref: RevisionRef
    pages: tuple[PageNumber, ...]
    disposition: Literal["packaging_artwork"]


def _path(home: Path, ref: RevisionRef) -> Path:
    return _archive_path(home / "pdf-page-reviews" / (str(ref.revision_id) + ".json"))


def reviewed_artwork_pages(home: Path, ref: RevisionRef, coverage: Coverage) -> frozenset[int]:
    try:
        data = _path(home, ref).read_bytes()
    except FileNotFoundError:
        return frozenset()
    review = _Review.model_validate_json(data)
    if review.ref != ref or not set(review.pages) <= set(coverage.failed):
        raise ValueError("PDF review does not match its source revision and failed pages")
    return frozenset(review.pages)


def record_reviewed_artwork(
    home: Path, ref: RevisionRef, pages: Iterable[int], *, allowed: Collection[RevisionRef],
) -> None:
    """Record the reviewed original pages without modifying the immutable revision."""
    revision = RevisionArchive(home).read(ref, allowed=allowed)
    coverage = revision.manifest.coverage
    selected = frozenset(pages)
    if (not isinstance(coverage, Coverage) or not selected or not selected <= set(coverage.failed)
            or not selected <= {row.locator.page for row in revision.source_map if row.kind == "image"}):
        raise ValueError("Packaging review requires failed PDF pages with archived images")
    path = _path(home, ref)
    review = _Review(ref=ref, pages=tuple(sorted(selected)), disposition="packaging_artwork")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".review-", delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(review.model_dump_json().encode())
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
