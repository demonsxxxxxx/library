from __future__ import annotations

from datetime import date
import json
from pathlib import Path

import httpx
import pytest

from tools.journal_collector import (
    Article,
    CrossrefSource,
    OpenAlexResolver,
    article_path,
    default_dates,
    _preferred_source_url,
    normalize_doi,
    normalize_license,
    normalize_work,
    normalized_license_allowed,
    safe_part,
)


class FakeJsonAPI:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def get_json(self, url, *, params):
        self.calls.append((url, dict(params)))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.mark.asyncio
async def test_crossref_source_follows_cursor_and_preserves_date_filters():
    api = FakeJsonAPI(
        [
            {"message": {"items": [{"DOI": "10.1000/one"}], "next-cursor": "next"}},
            {"message": {"items": [{"DOI": "10.1000/two"}], "next-cursor": "next"}},
        ]
    )
    source = CrossrefSource(api)

    rows = await source.works("2073-4468", date(2024, 1, 1), date(2024, 12, 31))

    assert [row["DOI"] for row in rows] == ["10.1000/one", "10.1000/two"]
    assert api.calls[0][1]["cursor"] == "*"
    assert api.calls[1][1]["cursor"] == "next"
    assert api.calls[0][1]["filter"] == "from-pub-date:2024-01-01,until-pub-date:2024-12-31"


def test_normalize_work_cleans_doi_abstract_and_license():
    article = normalize_work(
        {
            "DOI": "https://doi.org/10.1000/ABC.",
            "title": ["Example article"],
            "author": [{"given": "Ada", "family": "Lovelace"}],
            "published-online": {"date-parts": [[2025, 2]]},
            "abstract": "<jats:p>  An abstract. </jats:p>",
            "license": [{"URL": "https://creativecommons.org/licenses/cc-by/4.0/"}],
            "URL": "https://publisher.example/article",
        },
        {"name": "Example", "publisher": "Publisher", "issn": "1234-5678"},
    )

    assert article is not None
    assert article.doi == "10.1000/abc"
    assert article.abstract == "An abstract."
    assert article.license == "cc-by"
    assert article.published_date == "2025-02-01"
    assert article.authors == ["Ada Lovelace"]


def test_duplicate_articles_merge_only_missing_fields():
    base = Article(
        doi="10.1000/example",
        journal="J",
        publisher="P",
        issn="1",
        title="title",
        authors=[],
        published_date=None,
        article_type=None,
        volume=None,
        issue=None,
        pages=None,
        abstract=None,
        license=None,
        landing_url="https://doi.org/10.1000/example",
        source_urls=["https://one"],
    )
    other = Article(
        doi=base.doi,
        journal=base.journal,
        publisher=base.publisher,
        issn=base.issn,
        title=base.title,
        authors=[],
        published_date="2025-01-01",
        article_type=None,
        volume=None,
        issue=None,
        pages=None,
        abstract="abstract",
        license="cc-by",
        landing_url=base.landing_url,
        source_urls=["https://two"],
    )

    base.merge(other)

    assert base.abstract == "abstract"
    assert base.license == "cc-by"
    assert base.source_urls == ["https://one", "https://two"]
    assert base.published_date is None


def test_license_and_path_policy_is_strict():
    assert normalize_license("https://creativecommons.org/licenses/cc-by/4.0/") == "cc-by"
    assert normalized_license_allowed("cc-by")
    assert not normalized_license_allowed("cc-by-nc-sa")
    assert not normalized_license_allowed("subscription")
    assert normalize_doi("10.1000/foo") == "10.1000/foo"
    assert normalize_doi("not-a-doi") is None
    assert safe_part("../Biotech /2025") == "Biotech-2025"
    assert article_path(
        Article(
            doi="10.1000/foo/bar",
            journal="Biotechnology / Bioengineering",
            publisher="P",
            issn="1",
            title="t",
            authors=[],
            published_date="2025-01-01",
            article_type=None,
            volume=None,
            issue=None,
            pages=None,
            abstract=None,
            license="cc-by",
            landing_url="https://doi.org/10.1000/foo/bar",
        ),
        ".pdf",
    ).as_posix() == "fulltext/Biotechnology-Bioengineering/2025/10.1000-foo-bar.pdf"


def test_preferred_source_url_accepts_publisher_pdf_paths():
    article = Article(
        doi="10.1000/example",
        journal="J",
        publisher="P",
        issn="1",
        title="title",
        authors=[],
        published_date="2025-01-01",
        article_type=None,
        volume=None,
        issue=None,
        pages=None,
        abstract=None,
        license="cc-by",
        landing_url="https://doi.org/10.1000/example",
        source_urls=["https://publisher.example/article", "https://publisher.example/doi/pdf/10.1000/example"],
    )
    assert _preferred_source_url(article) == "https://publisher.example/doi/pdf/10.1000/example"


def test_default_date_window_is_two_years():
    start, end = default_dates(date(2026, 11, 12))
    assert end == date(2026, 11, 12)
    assert start == date(2024, 11, 12)
    assert (end - start).days == 730
    assert default_dates(date(2028, 2, 29))[0] == date(2026, 2, 28)


@pytest.mark.asyncio
async def test_openalex_resolver_returns_oa_location():
    api = FakeJsonAPI(
        [{
            "open_access": {"is_oa": True},
            "best_oa_location": {
                "pdf_url": "https://oa.example/article.pdf",
                "license": "cc-by",
            },
        }]
    )
    article = Article(
        doi="10.1000/example",
        journal="J",
        publisher="P",
        issn="1",
        title="title",
        authors=[],
        published_date="2025-01-01",
        article_type=None,
        volume=None,
        issue=None,
        pages=None,
        abstract=None,
        license=None,
        landing_url="https://doi.org/10.1000/example",
    )

    result = await OpenAlexResolver(api).resolve(article)

    assert result == ("open", "https://oa.example/article.pdf", "cc-by")


@pytest.mark.asyncio
async def test_download_rejects_unexpected_content_type(tmp_path: Path):
    from tools.journal_collector import download_article

    article = Article(
        doi="10.1000/example",
        journal="J",
        publisher="P",
        issn="1",
        title="title",
        authors=[],
        published_date="2025-01-01",
        article_type=None,
        volume=None,
        issue=None,
        pages=None,
        abstract=None,
        license="cc-by",
        landing_url="https://doi.org/10.1000/example",
        open_access_status="open",
        source_url="https://oa.example/article",
    )

    async def handler(_request):
        return httpx.Response(200, headers={"content-type": "application/zip"}, content=b"bad")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await download_article(client, article, tmp_path, max_bytes=100)

    assert article.content_status == "error"
    assert article.error_code == "unexpected_content_type"
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.asyncio
async def test_upload_staged_keeps_fulltext_within_staging_tree(tmp_path, monkeypatch):
    from tools import journal_collector as collector

    root = tmp_path / "stage"
    root.mkdir()
    fulltext = root / "fulltext" / "J" / "2025" / "supported.pdf"
    fulltext.parent.mkdir(parents=True)
    fulltext.write_bytes(b"synthetic fulltext")
    unrelated = tmp_path / "outside.pdf"
    unrelated.write_bytes(b"not staged")
    (root / "summary.json").write_text(json.dumps({
        "from_date": "2025-01-01", "until_date": "2025-12-31", "journals": ["J"],
    }), encoding="utf-8")
    rows = [{"doi": f"10.1000/{n}", "journal": "J", "published_date": "2025-01-01", "local_path": path}
            for n, path in enumerate(["fulltext/J/2025/supported.pdf", str(unrelated)])]
    (root / "manifest.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    uploaded = []

    async def fake_upload(_client, path, **_kwargs):
        uploaded.append(path)
        return {}

    monkeypatch.setattr(collector, "_upload_file", fake_upload)
    summary = await collector.upload_staged(root, base_url="https://library.example.test", api_token="")
    assert summary.upload_errors == 1
    assert summary.uploaded == 2
    assert fulltext in uploaded
    assert all(path.is_relative_to(root) for path in uploaded)
