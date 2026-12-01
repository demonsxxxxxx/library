"""Discover recent journal articles and stage permitted open full text.

The default command is read-only: it writes only to the requested staging
folder.  Library uploads require the explicit ``--upload`` flag.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Protocol
from urllib.parse import urlsplit

import httpx


LOG = logging.getLogger("journal_collector")

CROSSREF_API = "https://api.crossref.org"
CROSSREF_PAGE_SIZE = 200
OPENALEX_API = "https://api.openalex.org"
USER_AGENT = "LibraryJournalCollector/0.1 (metadata discovery; contact project owner)"
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_TIMEOUT = 30.0
OA_CONCURRENCY = 8
DOWNLOAD_CONCURRENCY = 4

JOURNALS: tuple[dict[str, Any], ...] = (
    {
        "name": "mAbs",
        "publisher": "Taylor & Francis / Landes Bioscience",
        "issn": "1942-0870",
        "issns": ("1942-0870", "1942-0862"),
    },
    {
        "name": "Antibodies",
        "publisher": "MDPI",
        "issn": "2073-4468",
        "issns": ("2073-4468",),
    },
    {
        "name": "Biotechnology and Bioengineering",
        "publisher": "Wiley",
        "issn": "1097-0290",
        "issns": ("1097-0290", "0006-3592"),
    },
    {
        "name": "Biotechnology Progress",
        "publisher": "AIChE / Wiley",
        "issn": "1520-6033",
        "issns": ("1520-6033", "8756-7938"),
    },
)

# Default to licences that are safe to copy into a company knowledge base.
# NC/ND and publisher-specific OA labels stay metadata-only until a separate
# rights review authorizes them.
RECOGNIZED_LICENSES = {
    "cc0",
    "cc-by",
    "public-domain",
}
DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$", re.IGNORECASE)
SAFE_PART_RE = re.compile(r"[^A-Za-z0-9._-]+")


class JsonHttpClient(Protocol):
    async def get_json(self, url: str, *, params: Mapping[str, Any]) -> dict[str, Any]: ...


class HttpError(RuntimeError):
    def __init__(self, code: str, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(slots=True)
class Article:
    doi: str
    journal: str
    publisher: str
    issn: str
    title: str
    authors: list[str]
    published_date: str | None
    article_type: str | None
    volume: str | None
    issue: str | None
    pages: str | None
    abstract: str | None
    license: str | None
    landing_url: str
    source_urls: list[str] = field(default_factory=list)
    open_access_status: str = "unknown"
    source_url: str | None = None
    content_type: str | None = None
    local_path: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    content_status: str = "metadata_only"
    fetched_at: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    crossref_download: tuple[str, str] | None = field(default=None, repr=False)

    def merge(self, other: "Article") -> None:
        """Merge duplicate ISSN results without making output order unstable."""
        if not self.abstract and other.abstract:
            self.abstract = other.abstract
        if not self.license and other.license:
            self.license = other.license
        self.source_urls = sorted(set(self.source_urls + other.source_urls))
        if self.crossref_download is None:
            self.crossref_download = other.crossref_download
        if self.source_url is None and other.source_url:
            self.source_url = other.source_url
        if self.open_access_status == "unknown" and other.open_access_status != "unknown":
            self.open_access_status = other.open_access_status


@dataclass(slots=True)
class RunSummary:
    from_date: str
    until_date: str
    journals: list[str]
    discovered: int = 0
    unique_doi: int = 0
    metadata_only: int = 0
    fulltext_downloaded: int = 0
    errors: int = 0
    fulltext_bytes: int = 0
    uploaded: int = 0
    upload_errors: int = 0
    journal_errors: list[dict[str, str]] = field(default_factory=list)


class HttpJson:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def get_json(self, url: str, *, params: Mapping[str, Any]) -> dict[str, Any]:
        try:
            response = await self.client.get(url, params=params)
        except httpx.HTTPError as exc:
            raise HttpError("http_request", str(exc)) from exc
        if response.status_code >= 400:
            raise HttpError(
                "http_status",
                f"HTTP {response.status_code} from {url}",
                status=response.status_code,
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise HttpError("invalid_json", f"invalid JSON from {url}") from exc
        if not isinstance(payload, dict):
            raise HttpError("invalid_json", f"JSON object expected from {url}")
        return payload


class CrossrefSource:
    def __init__(self, api: JsonHttpClient) -> None:
        self.api = api

    async def works(self, issn: str, start: date, end: date) -> list[dict[str, Any]]:
        cursor = "*"
        rows: list[dict[str, Any]] = []
        seen_pages: set[tuple[str, ...]] = set()
        while True:
            payload = await self.api.get_json(
                f"{CROSSREF_API}/journals/{issn}/works",
                params={
                    "filter": f"from-pub-date:{start.isoformat()},until-pub-date:{end.isoformat()}",
                    "rows": CROSSREF_PAGE_SIZE,
                    "cursor": cursor,
                },
            )
            message = payload.get("message")
            if not isinstance(message, dict):
                raise HttpError("invalid_crossref", f"missing message for ISSN {issn}")
            items = message.get("items")
            if not isinstance(items, list):
                raise HttpError("invalid_crossref", f"missing items for ISSN {issn}")
            # Scroll APIs can reuse a cursor as they advance. Detect repeated
            # results separately and fail rather than reporting a partial scan.
            identity = tuple(sorted(
                (normalize_doi(item.get("DOI")) if isinstance(item, dict) else None)
                or json.dumps(item, sort_keys=True)
                for item in items
            ))
            if identity in seen_pages:
                raise HttpError("crossref_repeated_page", f"repeated result page for ISSN {issn}")
            seen_pages.add(identity)
            rows.extend(item for item in items if isinstance(item, dict))
            if len(items) < CROSSREF_PAGE_SIZE:
                return rows
            next_cursor = message.get("next-cursor")
            if not isinstance(next_cursor, str) or not next_cursor.strip():
                raise HttpError("invalid_crossref", f"missing next cursor after a full page for ISSN {issn}")
            cursor = next_cursor


def parse_date_parts(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    parts = value.get("date-parts")
    if not isinstance(parts, list) or not parts or not isinstance(parts[0], list):
        return None
    nums = parts[0]
    if not nums or not isinstance(nums[0], int):
        return None
    try:
        year = nums[0]
        month = nums[1] if len(nums) > 1 and isinstance(nums[1], int) else 1
        day = nums[2] if len(nums) > 2 and isinstance(nums[2], int) else 1
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def clean_abstract(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = re.sub(r"<[^>]+>", " ", value)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def normalize_doi(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    doi = value.strip()
    doi, was_link = re.subn(r"^https?://doi\.org/", "", doi, flags=re.IGNORECASE)
    if was_link:
        doi = doi.rstrip(".,;)")
    # Preserve punctuation on the bare DOI supplied by the metadata API.
    return doi.lower() if DOI_RE.fullmatch(doi) else None


def normalize_license(value: Any) -> str | None:
    if isinstance(value, str):
        raw = value
    elif isinstance(value, dict):
        raw = str(value.get("URL") or value.get("url") or value.get("content-version") or "")
    else:
        return None
    raw = raw.strip().lower()
    if not raw:
        return None
    match = re.search(r"creativecommons\.org/licenses/([^/]+)", raw)
    if match:
        value = match.group(1).replace("/", "-")
        return value if value.startswith(("cc-", "cc0")) else f"cc-{value}"
    return raw


def normalized_license_allowed(value: str | None) -> bool:
    if not value:
        return False
    normalized = value.lower().replace("_", "-")
    if normalized in RECOGNIZED_LICENSES:
        return True
    return bool(re.fullmatch(r"cc-(?:by|0)(?:-\d+(?:\.\d+)*)?", normalized))


def _authors(item: Mapping[str, Any]) -> list[str]:
    result: list[str] = []
    for author in item.get("author", []) or []:
        if not isinstance(author, dict):
            continue
        name = " ".join(
            part for part in (author.get("given"), author.get("family")) if isinstance(part, str) and part
        )
        if not name and isinstance(author.get("name"), str):
            name = author["name"]
        if name:
            result.append(name)
    return result


def _links(item: Mapping[str, Any]) -> list[str]:
    urls = []
    for link in item.get("link", []) or []:
        if isinstance(link, dict) and isinstance(link.get("URL"), str):
            urls.append(link["URL"])
    if isinstance(item.get("URL"), str):
        urls.append(item["URL"])
    return sorted(set(urls))


def _crossref_download(item: Mapping[str, Any]) -> tuple[str, str] | None:
    def version(entry: dict) -> str | None:
        value = entry.get("content-version")
        if not isinstance(value, str):
            return None
        value = value.strip().lower()
        return value if value in {"am", "vor"} else None

    by_version: dict[str, set[str | None]] = {}
    today = datetime.now(timezone.utc).date()
    for license_item in item.get("license") or []:
        if not isinstance(license_item, dict) or not (key := version(license_item)):
            continue
        values = by_version.setdefault(key, set())
        if "start" in license_item:
            start = license_item["start"]
            parts = start.get("date-parts") if isinstance(start, dict) else None
            if (not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], list)
                    or len(parts[0]) != 3 or any(type(value) is not int for value in parts[0])):
                values.add(None)  # A declared but unverified effective date is ambiguous.
                continue
            try:
                starts_on = date(*parts[0])
            except (ValueError, OverflowError):
                values.add(None)
                continue
            if starts_on > today:
                continue
        values.add(normalize_license(license_item.get("URL")))

    versions: dict[str, set[str | None]] = {}
    pdf_urls: set[str] = set()
    for link in item.get("link") or []:
        if not isinstance(link, dict) or not isinstance(url := link.get("URL"), str):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        versions.setdefault(url, set()).add(version(link))
        path = parsed.path.lower().rstrip("/")
        content_type = link.get("content-type")
        if (isinstance(content_type, str) and content_type.split(";", 1)[0].strip().lower() == "application/pdf"
                or path.endswith((".pdf", "/pdf")) or "/pdf/" in path):
            pdf_urls.add(url)

    for url in sorted(pdf_urls):
        if len(versions[url]) != 1 or None in versions[url]:
            continue
        key = next(iter(versions[url]))
        values = by_version.get(key, set())
        if len(values) == 1 and normalized_license_allowed(value := next(iter(values))) and value is not None:
            return url, value
    return None


def normalize_work(item: Mapping[str, Any], journal: Mapping[str, Any]) -> Article | None:
    doi = normalize_doi(item.get("DOI"))
    if not doi:
        return None
    links = _links(item)
    landing = str(item.get("URL") or f"https://doi.org/{doi}")
    licenses = item.get("license") or []
    license_value = normalize_license(licenses[0] if isinstance(licenses, list) and licenses else licenses)
    return Article(
        doi=doi,
        journal=str(journal["name"]),
        publisher=str(journal["publisher"]),
        issn=str(journal["issn"]),
        title=str((item.get("title") or [doi])[0]).strip(),
        authors=_authors(item),
        published_date=(
            parse_date_parts(item.get("published-online"))
            or parse_date_parts(item.get("published-print"))
            or parse_date_parts(item.get("published"))
        ),
        article_type=str(item.get("subtype") or item.get("type") or "") or None,
        volume=str(item.get("volume")) if item.get("volume") is not None else None,
        issue=str(item.get("issue")) if item.get("issue") is not None else None,
        pages=str(item.get("page")) if item.get("page") is not None else None,
        abstract=clean_abstract(item.get("abstract")),
        license=license_value,
        landing_url=landing,
        source_urls=links,
        crossref_download=_crossref_download(item),
    )


class OpenAlexResolver:
    def __init__(self, api: JsonHttpClient) -> None:
        self.api = api

    async def resolve(self, article: Article) -> tuple[str, str | None, str | None]:
        payload = await self.api.get_json(
            f"{OPENALEX_API}/works/https://doi.org/{article.doi}",
            params={},
        )
        open_access = payload.get("open_access")
        status = "unknown"
        if isinstance(open_access, dict) and open_access.get("is_oa") is True:
            status = "open"
        best = payload.get("best_oa_location")
        if not isinstance(best, dict):
            return status, None, None
        url = best.get("pdf_url")
        license_value = best.get("license")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return status, None, str(license_value) if license_value else None
        return status, url, str(license_value) if license_value else None


def safe_part(value: str, *, fallback: str = "unknown", max_length: int = 100) -> str:
    cleaned = SAFE_PART_RE.sub("-", value).strip("-._")
    return (cleaned[:max_length] or fallback)


def _doi_stem(doi: Any) -> str:
    normalized = normalize_doi(doi)
    if normalized is None:
        raise ValueError("staged article has no valid DOI")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _card_name(doi: Any) -> str:
    return f"{_doi_stem(doi)}.json"


def article_path(article: Article, suffix: str) -> Path:
    year = (article.published_date or "unknown")[:4]
    return Path("fulltext") / safe_part(article.journal) / year / f"{_doi_stem(article.doi)}{suffix}"


def metadata_card(article: Article) -> dict[str, Any]:
    data = asdict(article)
    del data["crossref_download"]
    data["record_type"] = "journal_article"
    data["schema_version"] = 1
    return data


def _manifest_line(article: Article) -> dict[str, Any]:
    return metadata_card(article)


async def download_article(
    client: httpx.AsyncClient,
    article: Article,
    root: Path,
    *,
    max_bytes: int,
) -> None:
    if article.open_access_status != "open" or not article.source_url:
        return
    temporary = root / article_path(article, ".part")
    temporary.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total = 0
    try:
        async with client.stream("GET", article.source_url, follow_redirects=True) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type not in {"application/pdf", "text/html", "application/xhtml+xml"}:
                raise HttpError("unexpected_content_type", f"unsupported content type {content_type or 'unknown'}")
            article.content_type = content_type
            length = response.headers.get("content-length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise HttpError("download_too_large", f"content-length exceeds {max_bytes}")
            with temporary.open("wb") as handle:
                async for chunk in response.aiter_bytes(64 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise HttpError("download_too_large", f"download exceeds {max_bytes}")
                    digest.update(chunk)
                    handle.write(chunk)
        suffix = ".pdf" if content_type == "application/pdf" else ".html"
        relative = article_path(article, suffix)
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary.replace(destination)
    except (httpx.HTTPError, OSError, HttpError) as exc:
        temporary.unlink(missing_ok=True)
        article.content_status = "error"
        article.error_code = getattr(exc, "code", "download_error")
        article.error_message = str(exc)
        return
    article.local_path = relative.as_posix()
    article.size_bytes = total
    article.sha256 = digest.hexdigest()
    article.content_status = "fulltext_downloaded"
    article.fetched_at = datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str) -> date:
    return date.fromisoformat(value)


def default_dates(today: date | None = None) -> tuple[date, date]:
    end = today or datetime.now(timezone.utc).date()
    try:
        start = end.replace(year=end.year - 2)
    except ValueError:
        # February 29 has no two-years-earlier counterpart.
        start = end.replace(year=end.year - 2, day=28)
    return start, end


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


async def _prepare_article(
    article: Article,
    resolver: OpenAlexResolver | None,
    semaphore: asyncio.Semaphore,
) -> dict[str, Any] | None:
    """Authorize only a URL paired with an allowed license from the same source."""
    article.open_access_status = "unknown"
    article.source_url = None
    if article.crossref_download:
        article.source_url, article.license = article.crossref_download
        article.open_access_status = "open"
        return None
    if resolver:
        try:
            async with semaphore:
                status, source_url, resolver_license = await resolver.resolve(article)
            if status != "open":
                article.open_access_status = status
                return None
            license_value = normalize_license(resolver_license)
            if not source_url or not normalized_license_allowed(license_value):
                article.open_access_status = "license_unclear" if source_url else "unknown"
                return None
            article.open_access_status = "open"
            article.source_url = source_url
            article.license = license_value
        except HttpError as exc:
            return {
                "doi": article.doi,
                "error_code": exc.code,
                "error_message": str(exc),
            }
    return None


async def _download_prepared_article(
    client: httpx.AsyncClient,
    article: Article,
    output: Path,
    max_bytes: int,
    semaphore: asyncio.Semaphore,
) -> None:
    async with semaphore:
        await download_article(client, article, output, max_bytes=max_bytes)


async def collect(
    output: Path,
    start: date,
    end: date,
    *,
    resolve_oa: bool = True,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> RunSummary:
    output.mkdir(parents=True, exist_ok=True)
    summary = RunSummary(start.isoformat(), end.isoformat(), [j["name"] for j in JOURNALS])
    errors: list[dict[str, Any]] = []
    articles: dict[str, Article] = {}
    ordered_articles: list[Article]
    async with httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        timeout=httpx.Timeout(DEFAULT_TIMEOUT, connect=15.0),
        follow_redirects=True,
        trust_env=False,
    ) as client:
        source = CrossrefSource(HttpJson(client))
        resolver = OpenAlexResolver(HttpJson(client)) if resolve_oa else None
        for journal in JOURNALS:
            journal_rows = 0
            for issn in journal["issns"]:
                try:
                    works = await source.works(issn, start, end)
                except HttpError as exc:
                    summary.journal_errors.append({
                        "journal": journal["name"],
                        "issn": issn,
                        "error_code": exc.code,
                        "error_message": str(exc),
                    })
                    errors.append({
                        "journal": journal["name"],
                        "issn": issn,
                        "error_code": exc.code,
                        "error_message": str(exc),
                    })
                    continue
                journal_rows += len(works)
                for work in works:
                    article = normalize_work(work, journal)
                    if article is None:
                        errors.append({
                            "journal": journal["name"],
                            "error_code": "missing_doi",
                            "error_message": "Crossref work has no valid DOI",
                        })
                        continue
                    prior = articles.get(article.doi)
                    if prior:
                        prior.merge(article)
                    else:
                        articles[article.doi] = article
            summary.discovered += journal_rows
        summary.unique_doi = len(articles)
        ordered_articles = sorted(articles.values(), key=lambda row: row.doi)
        if resolver:
            oa_semaphore = asyncio.Semaphore(OA_CONCURRENCY)
            preparation_results = await asyncio.gather(*(
                _prepare_article(article, resolver, oa_semaphore)
                for article in ordered_articles
            ))
            errors.extend(result for result in preparation_results if result is not None)
        else:
            no_resolver_semaphore = asyncio.Semaphore(1)
            for article in ordered_articles:
                await _prepare_article(article, None, no_resolver_semaphore)
        download_semaphore = asyncio.Semaphore(DOWNLOAD_CONCURRENCY)
        await asyncio.gather(*(
            _download_prepared_article(client, article, output, max_bytes, download_semaphore)
            for article in ordered_articles
            if article.open_access_status == "open" and article.source_url
        ))
        for article in ordered_articles:
            card_path = output / "metadata" / _card_name(article.doi)
            _write_json(card_path, metadata_card(article))
            if article.content_status == "fulltext_downloaded":
                summary.fulltext_downloaded += 1
                summary.fulltext_bytes += article.size_bytes or 0
            elif article.content_status == "error":
                summary.errors += 1
                errors.append({
                    "doi": article.doi,
                    "error_code": article.error_code,
                    "error_message": article.error_message,
                })
            else:
                summary.metadata_only += 1
    manifest = output / "manifest.jsonl"
    with manifest.open("w", encoding="utf-8", newline="\n") as handle:
        for article in ordered_articles:
            handle.write(json.dumps(_manifest_line(article), ensure_ascii=False, sort_keys=True) + "\n")
    errors_path = output / "errors.jsonl"
    with errors_path.open("w", encoding="utf-8", newline="\n") as handle:
        for error in errors:
            handle.write(json.dumps(error, ensure_ascii=False, sort_keys=True) + "\n")
    _write_json(output / "summary.json", asdict(summary))
    return summary


async def _upload_file(
    client: httpx.AsyncClient,
    path: Path,
    *,
    remote_path: str,
    display_name: str,
) -> dict[str, Any]:
    params = {
        "remote_path": remote_path,
        "display_name": display_name,
        "on_conflict": "skip",
    }
    try:
        with path.open("rb") as handle:
            response = await client.post(
                "/v1/upload",
                params=params,
                files={"file": (path.name, handle, "application/octet-stream")},
            )
    except (httpx.HTTPError, OSError) as exc:
        raise HttpError("upload_request", str(exc)) from exc
    if not response.is_success:
        raise HttpError("upload_http", f"HTTP {response.status_code} for {path.name}", status=response.status_code)
    try:
        payload = response.json()
    except ValueError as exc:
        raise HttpError("upload_invalid_json", f"invalid upload response for {path.name}") from exc
    if not isinstance(payload, dict):
        raise HttpError("upload_invalid_json", f"object upload response expected for {path.name}")
    return payload


def _staged_path(root: Path, relative: Path, *, directory: str) -> Path:
    target = (root / relative).resolve()
    if relative.anchor or not target.is_relative_to(root / directory):
        raise HttpError("upload_path", "upload path is outside its staging directory")
    return target


async def upload_staged(
    output: Path,
    *,
    base_url: str,
    api_token: str | None,
) -> RunSummary:
    output = output.resolve()
    summary_data = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    summary = RunSummary(**summary_data)
    rows = [json.loads(line) for line in (output / "manifest.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    token = api_token
    if token is None:
        import os

        token = os.environ.get("LIBRARY_API_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    client = httpx.AsyncClient(
        base_url=base_url,
        headers=headers,
        timeout=httpx.Timeout(120.0, connect=20.0),
        follow_redirects=False,
        trust_env=False,
    )
    try:
        for row in rows:
            doi = row.get("doi")
            journal = safe_part(str(row.get("journal") or "unknown"))
            year = str(row.get("published_date") or "unknown")[:4]
            try:
                card_name = _card_name(doi)
                card = _staged_path(output, Path("metadata") / card_name, directory="metadata")
                fulltext = (_staged_path(output, Path(row["local_path"]), directory="fulltext")
                            if row.get("local_path") else None)
                await _upload_file(
                    client,
                    card,
                    remote_path=f"/journals/{journal}/{year}/",
                    display_name=card_name,
                )
                summary.uploaded += 1
                if fulltext and fulltext.is_file():
                    await _upload_file(
                        client,
                        fulltext,
                        remote_path=f"/journals/{journal}/{year}/",
                        display_name=fulltext.name,
                    )
                    summary.uploaded += 1
            except (HttpError, OSError, TypeError, ValueError) as exc:
                summary.upload_errors += 1
                LOG.warning("upload failed for %s: %s", doi, exc)
    finally:
        await client.aclose()
    _write_json(output / "summary.json", asdict(summary))
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="staging directory")
    parser.add_argument("--from-date", help="inclusive ISO date; defaults to two years ago")
    parser.add_argument("--until-date", help="inclusive ISO date; defaults to today UTC")
    parser.add_argument("--no-oa-resolver", action="store_true", help="do not query OpenAlex")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--upload", action="store_true", help="explicitly upload staged records to Library")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--api-token", default=None, help="Library API token; prefer LIBRARY_API_TOKEN")
    return parser


async def async_main(args: argparse.Namespace) -> int:
    default_start, default_end = default_dates()
    start = _parse_iso(args.from_date) if args.from_date else default_start
    end = _parse_iso(args.until_date) if args.until_date else default_end
    if start > end:
        raise SystemExit("--from-date must be on or before --until-date")
    summary = await collect(
        args.output,
        start,
        end,
        resolve_oa=not args.no_oa_resolver,
        max_bytes=args.max_bytes,
    )
    if args.upload:
        summary = await upload_staged(args.output, base_url=args.base_url, api_token=args.api_token)
    print(json.dumps(asdict(summary), ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if not summary.journal_errors and summary.upload_errors == 0 else 1


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return asyncio.run(async_main(build_parser().parse_args()))


if __name__ == "__main__":
    sys.exit(main())
