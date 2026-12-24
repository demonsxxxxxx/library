"""Shared page-layout records and the independent offline layout projection."""
import os
import re
import subprocess
from collections import Counter
from pathlib import Path
from pydantic import BaseModel

from .models import Digest, NormalizedBox, PageNumber
from .table_data import TableGrid

FIGURE_REGION_KINDS = {"image", "chart"}
CAPTION_REGION_KINDS = {"vision_footnote", "figure_caption", "image_caption"}
FIGURE_PROJECTION = "ocr-crop-caption-v2"
_NUMBERED_FIGURE = re.compile(r"^(?:图\s*[零〇一二三四五六七八九十百千0-9]+|fig(?:ure)?\.?\s*\d+)", re.I)
_FIGURE_PAGE_AUXILIARY = {"aside_text", "number", "seal", "header_image", "footer_image"}


def under_figure(figure: NormalizedBox, caption: NormalizedBox) -> bool:
    left, _, right, bottom = figure
    x, top, end, _ = caption
    return 0 <= top - bottom <= 0.025 and left - 0.01 <= x < end <= right + 0.01


class Region(BaseModel):
    kind: str
    bbox: NormalizedBox | None
    text: str
    caption: str
    grid: TableGrid | None = None

    def is_caption(self) -> bool:
        # Paddle also uses figure_title for section headings and table titles.
        return bool(self.bbox and self.text.strip() and (
            self.kind in CAPTION_REGION_KINDS
            or (self.kind == "figure_title" and _NUMBERED_FIGURE.match(self.text.strip()))
        ))


def _side_edges(figure: NormalizedBox, caption: NormalizedBox) -> set[str]:
    """Compare edges of sideways scans in the original, unrotated page frame."""
    left, top, right, bottom = figure
    x, y, end, low = caption
    if low - y <= end - x or not top - 0.01 <= y < low <= bottom + 0.01:
        return set()
    # Separately detected boxes may overlap slightly along the printed border.
    overlap = min(0.004, (end - x) / 5)
    return {side for side, gap in (("right", x - right), ("left", left - end))
            if -overlap <= gap <= 0.025}


def caption_pairs(regions: list[Region]) -> dict[NormalizedBox, Region]:
    """One-to-one layout evidence. Never decide the direction by page dimensions."""
    figures = [r.bbox for r in regions if r.kind in FIGURE_REGION_KINDS and r.bbox]
    if not figures:
        return {}
    captions = [r for r in regions if r.is_caption()]
    sides = []
    votes = set()
    pairs = []
    for cap in captions:
        if not cap.bbox:
            continue
        numbered = _NUMBERED_FIGURE.match(cap.text.strip())
        choices = []
        for box in figures:
            if under_figure(box, cap.bbox):
                pairs.append((box, cap))
            if numbered:
                choices.extend((edge, box, cap) for edge in _side_edges(box, cap.bbox))
        # A caption in the gutter may touch both columns. Only an unambiguous
        # edge elsewhere on the same page can resolve that direction.
        if len(choices) == 1:
            votes.add(choices[0][0])
        sides.extend(choices)
    if len(votes) == 1:
        pairs.extend((box, cap) for edge, box, cap in sides if edge in votes)
    by_box = Counter(box for box, _ in pairs)
    by_caption = Counter(cap.bbox for _, cap in pairs)
    return {box: cap for box, cap in pairs if by_box[box] == by_caption[cap.bbox] == 1}


def table_group(regions: list[Region]) -> tuple[NormalizedBox, Region] | None:
    """One numbered caption spanning aligned tables, with no competing figure.

    A scanned record can be segmented into a small header and a body grid
    per column. Keep the whole group as one occurrence on the source page.
    """
    if any(r.kind in FIGURE_REGION_KINDS for r in regions):
        return None
    captions = [r for r in regions if r.is_caption()]
    if len(captions) != 1 or not _NUMBERED_FIGURE.match(captions[0].text.strip()):
        return None
    cap = captions[0]
    tables = [r.bbox for r in regions if r.kind == "table"]
    if len(tables) < 2 or None in tables or not cap.bbox:
        return None
    # Project onto reading axes for comparison only. Never rotate the saved boxes.
    x, y, right, bottom = cap.bbox
    sideways = bottom - y > right - x
    axis = (1, 0, 3, 2) if sideways else (0, 1, 2, 3)
    a, b, c, d = axis
    lo, hi = cap.bbox[a], cap.bbox[c]
    # Either side is possible on a rotated scan. Only consider a caption
    # outside the group, close to both adjoining table ends.
    edge = min(box[b] for box in tables)
    before = sideways and cap.bbox[d] <= edge
    distances = [box[b] - cap.bbox[d] if before else cap.bbox[b] - box[d] for box in tables]
    if min(distances) < 0:
        return None
    ends = sorted((box for box, gap in zip(tables, distances) if gap <= 0.04), key=lambda box: box[a])
    if len(ends) < 2 or any(left[c] > right_box[a] for left, right_box in zip(ends, ends[1:])):
        return None
    if not (ends[0][a] <= lo < ends[0][c] and ends[-1][a] < hi <= ends[-1][c]):
        return None
    # Reject a stray grid outside the columns or with no common reading row.
    if max(box[b] for box in ends) >= min(box[d] for box in ends):
        return None
    for box in tables:
        if box in ends:
            continue
        # Only a contiguous header in the same column can extend a grid.
        columns = [col for col in ends if col[a] - 0.01 <= box[a] < box[c] <= col[c] + 0.01]
        if len(columns) != 1:
            return None
        col = columns[0]
        gap = box[b] - col[d] if before else col[b] - box[d]
        if not -0.01 <= gap <= 0.04:
            return None
    x0, y0, x1, y1 = zip(*tables)
    return (min(x0), min(y0), max(x1), max(y1)), cap


class LayoutPage(BaseModel):
    page: PageNumber
    regions: list[Region]

    def is_figure_only(self) -> bool:
        """A located figure with no detected body, caption, table or unknown block."""
        return (any(r.kind in FIGURE_REGION_KINDS and r.bbox is not None for r in self.regions)
                and all(r.kind in FIGURE_REGION_KINDS or r.kind in _FIGURE_PAGE_AUXILIARY
                        for r in self.regions))


class Layout(BaseModel):
    source_sha256: Digest
    versions: dict[str, str]
    complete: bool  # conversion finished; not a claim about reading order
    pages: list[LayoutPage]
    warning: str | None = None

    def check_source(self, digest: str, total: int):
        if self.source_sha256 != digest or [p.page for p in self.pages] != list(range(1, total + 1)):
            raise ValueError("layout source or physical pages do not match")


def local_layout(pdf: bytes, python: str, cache: str) -> Layout:
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "PATH", "TMP", "TEMP", "TMPDIR", "HOME", "USERPROFILE", "LOCALAPPDATA",
    }}
    env.update(HF_HOME=str(Path(cache).resolve()), HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
               HF_HUB_DISABLE_TELEMETRY="1", OMP_NUM_THREADS="4")
    result = subprocess.run([python, "-I", "-B", str(Path(__file__).with_name("_layout_worker.py"))],
                            input=pdf, capture_output=True, env=env, timeout=150, check=True)
    return Layout.model_validate_json(result.stdout)
