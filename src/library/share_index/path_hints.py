"""On-demand filename hints for the private catalogue and owner discovery."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from pathlib import PurePosixPath

EXACT_TITLE = 4

# Shared with catalogue_discovery. Keep its grouping key independent of ranking.
DATE = re.compile(r"(?<!\d)(?:19|20)\d\d[-_.]?(?:0[1-9]|1[012])[-_.]?(?:0[1-9]|[12]\d|3[01])(?!\d)")
VERSION = re.compile(
    r"(?<![a-z0-9])(?:v(?:er(?:sion)?)?|rev(?:ision)?)[ _.-]*(\d{1,4}(?:\.\d+)*)(?![a-z0-9])"
    r"|第\s*(\d{1,4}(?:\.\d+)*)\s*版"
)


def norm(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def marker_number(match: re.Match) -> tuple[int, ...]:
    return tuple(map(int, (match[1] or match[2]).split(".")))


def version_key(path: str):
    """Discovery groups require a single explicit version and a meaningful title."""
    p = PurePosixPath(path)
    stem = norm(p.stem)
    markers = list(VERSION.finditer(stem))
    if len(markers) != 1:
        return None
    (match,) = markers
    rest = DATE.sub("", stem[: match.start()] + stem[match.end() :]).strip(" _-.()")
    if not any(c.isalpha() for c in rest):
        return None
    return (str(p.parent), rest, p.suffix.casefold()), marker_number(match)


def _only_markers(stem: str, start: int) -> bool:
    """Accept a trailing version and/or a valid date, keeping all qualifiers."""
    version = stamp = False
    while start < len(stem):
        if stem[start] in " _-.()":
            start += 1
            continue
        marker = VERSION.match(stem, start)
        if marker and not version:
            version = True
            start = marker.end()
            continue
        day = DATE.match(stem, start)
        if not day or stamp:
            return False
        digits = re.sub(r"[-_.]", "", day[0])
        try:
            date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
        except ValueError:
            return False
        stamp = True
        start = day.end()
    return version or stamp


def title_rank(path: str, term: str) -> int:
    """Rank an already matched path against a normalized question term.

    Adapted from SAG-Wiki d5d26a5 store_names.rs matching_name_entries.
    Library also recognizes stems and distinguishes hits in parent folders.
    """
    name = norm(path.rpartition("/")[2])
    if not name.startswith(term):
        return 1 if term in name else 0
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem or extension.isdecimal():
        stem = name
    if name == term or stem == term:
        return EXACT_TITLE
    if _only_markers(stem, len(term)):
        return 3
    return 2
