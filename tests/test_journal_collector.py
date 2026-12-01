from __future__ import annotations

import asyncio
from datetime import date
import json
from pathlib import Path

import httpx
import pytest

from tools.journal_collector import (
    Article,
    CrossrefSource,
    HttpError,
    OpenAlexResolver,
    article_path,
    default_dates,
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
    def page(start, count):
        return [{"DOI": f"10.1000/{number}"} for number in range(start, start + count)]

    api = FakeJsonAPI(
        [
            {"message": {"items": page(0, 200), "next-cursor": "next"}},
            {"message": {"items": page(200, 200), "next-cursor": "next"}},
            {"message": {"items": page(400, 1), "next-cursor": "next"}},
        ]
    )
    source = CrossrefSource(api)

    rows = await source.works("2073-4468", date(2024, 1, 1), date(2024, 12, 31))

    assert rows == page(0, 401)
    assert api.calls[0][1]["cursor"] == "*"
    assert api.calls[1][1]["cursor"] == "next"
    assert api.calls[2][1]["cursor"] == "next"
    assert api.calls[0][1]["filter"] == "from-pub-date:2024-01-01,until-pub-date:2024-12-31"


@pytest.mark.asyncio
@pytest.mark.parametrize("next_cursor", ["next", "*", None])
async def test_crossref_rejects_repeated_page_or_missing_cursor(next_cursor):
    page = [{"DOI": f"10.1000/{number}"} for number in range(200)]
    api = FakeJsonAPI([
        {"message": {"items": page, "next-cursor": next_cursor}},
        {"message": {"items": page[::-1], "next-cursor": "another"}},
    ])
    with pytest.raises(HttpError) as error:
        await CrossrefSource(api).works("2073-4468", date(2024, 1, 1), date(2024, 12, 31))
    assert error.value.code == ("crossref_repeated_page" if next_cursor else "invalid_crossref")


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
    assert normalize_doi("10.1000/foo)") == "10.1000/foo)"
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
    ).parent.as_posix() == "fulltext/Biotechnology-Bioengineering/2025"


@pytest.mark.asyncio
@pytest.mark.parametrize(("license_version", "link_version", "conflict", "allowed"), [
    ("am", "vor", False, False),
    ("am", "AM", False, True),
    ("vor", "vor", False, True),
    ("vor", "vor", True, False),
    ("am", None, False, False),
    (None, "am", False, False),
    ("unspecified", "unspecified", False, False),
])
async def test_crossref_download_requires_an_unambiguous_matching_version(
    license_version, link_version, conflict, allowed,
):
    from tools.journal_collector import _prepare_article

    url = "https://publisher.example/doi/pdf/10.1000/example"
    licenses = [{"URL": "cc-by", "content-version": license_version}]
    if conflict or license_version != "vor":
        licenses.append({"URL": "subscription", "content-version": "vor"})
    article = normalize_work({"DOI": "10.1000/example", "license": licenses,
                              "link": [{"URL": url, "content-version": link_version}]},
                             {"name": "Example", "publisher": "Publisher", "issn": "1234-5678"})
    assert article is not None
    await _prepare_article(article, None, asyncio.Semaphore(1))
    assert (article.open_access_status == "open") == allowed
    assert article.source_url == (url if allowed else None)
    assert article.content_status == "metadata_only"


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "allowed"), [
    ({"date-parts": [[2099, 1, 1]]}, False),
    ({"date-parts": [[2020, 1, 1]]}, True),
    ({"date-parts": [[2020, 2, 30]]}, False),
    ({"date-parts": [[10**30, 1, 1]]}, False),
    ({"date-parts": [[2020]]}, False),
    (None, False),
])
async def test_crossref_download_respects_declared_license_effective_date(start, allowed):
    from tools.journal_collector import _prepare_article

    url = "https://publisher.example/fixture.pdf"
    article = normalize_work({"DOI": "10.1000/example", "license": [
        {"URL": "cc-by", "content-version": "vor", "start": start},
    ], "link": [{"URL": url, "content-version": "vor"}]},
        {"name": "Example", "publisher": "Publisher", "issn": "1234-5678"})
    assert article is not None
    await _prepare_article(article, None, asyncio.Semaphore(1))
    assert article.source_url == (url if allowed else None)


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
@pytest.mark.parametrize(("openalex_location", "expected_url"), [
    ({"license": "cc-by"}, None),
    ({"pdf_url": "https://oa.example/article.pdf"}, None),
    ({"pdf_url": "https://oa.example/article.pdf", "license": "cc-by-nc"}, None),
    ({"pdf_url": "https://oa.example/article.pdf", "license": "cc-by"}, "https://oa.example/article.pdf"),
])
async def test_openalex_download_requires_a_license_for_its_own_url(openalex_location, expected_url):
    from tools.journal_collector import _prepare_article

    article = normalize_work({
        "DOI": "10.1000/example",
        "license": [{"URL": "subscription"}],
        "link": [{"URL": "https://publisher.example/article.pdf"}],
    }, {"name": "Example", "publisher": "Publisher", "issn": "1234-5678"})
    assert article is not None
    api = FakeJsonAPI([{"open_access": {"is_oa": True}, "best_oa_location": openalex_location}])

    assert await _prepare_article(article, OpenAlexResolver(api), asyncio.Semaphore(1)) is None

    assert article.source_url == expected_url
    assert (article.open_access_status == "open") == (expected_url is not None)
    assert article.content_status == "metadata_only"
    assert article.license == ("cc-by" if expected_url else "subscription")


@pytest.mark.asyncio
async def test_openalex_cannot_use_crossref_license_when_crossref_has_no_pdf():
    from tools.journal_collector import _prepare_article

    article = normalize_work({"DOI": "10.1000/example", "license": [{"URL": "cc-by"}]},
                             {"name": "Example", "publisher": "Publisher", "issn": "1234-5678"})
    assert article is not None
    api = FakeJsonAPI([{"open_access": {"is_oa": True},
                        "best_oa_location": {"pdf_url": "https://oa.example/article.pdf"}}])

    await _prepare_article(article, OpenAlexResolver(api), asyncio.Semaphore(1))

    assert len(api.calls) == 1
    assert article.source_url is None
    assert article.open_access_status == "license_unclear"
    assert article.content_status == "metadata_only"


@pytest.mark.asyncio
async def test_doi_names(tmp_path, monkeypatch):
    from tools import journal_collector as collector

    dois = ["10.1000/foo/bar", "10.1000/foo-bar", "10.1000/foo-bar)",
            "10.1000/" + "a" * 180 + "b", "10.1000/" + "a" * 180 + "c"]
    stems = [collector._doi_stem(doi) for doi in dois]
    assert len(set(stems)) == len(dois)
    assert stems[0] == collector._doi_stem("https://doi.org/10.1000/FOO/BAR")
    journal = {"name": "J", "publisher": "P", "issn": "1", "issns": ("1",)}
    monkeypatch.setattr(collector, "JOURNALS", (journal,))

    async def works(self, issn, start, end):
        return [{"DOI": doi, "published": {"date-parts": [[2025, 1, 1]]},
                 "license": [{"URL": "cc-by", "content-version": "vor"}],
                 "link": [{"URL": f"https://example.test/{number}.pdf", "content-version": "vor"}]}
                for number, doi in enumerate(dois)]

    async def download(_client, article, output, *, max_bytes):
        relative = collector.article_path(article, ".pdf")
        assert collector.article_path(article, ".part").stem == relative.stem
        destination = output / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(article.doi, encoding="utf-8")
        article.local_path = relative.as_posix()
        article.content_status = "fulltext_downloaded"

    monkeypatch.setattr(collector.CrossrefSource, "works", works)
    monkeypatch.setattr(collector, "download_article", download)
    summary = await collector.collect(tmp_path, date(2025, 1, 1), date(2025, 12, 31), resolve_oa=False)
    assert summary.fulltext_downloaded == len(dois)
    cards = list((tmp_path / "metadata").glob("*.json"))
    assert {json.loads(path.read_text(encoding="utf-8"))["doi"] for path in cards} == set(dois)
    assert len({path.name.casefold() for path in cards}) == len(dois)

    rows = [json.loads(line) for line in (tmp_path / "manifest.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len({row["local_path"].casefold() for row in rows}) == len(dois)
    assert all((tmp_path / row["local_path"]).read_text(encoding="utf-8") == row["doi"] for row in rows)
    uploaded = []

    async def upload(_client, path, *, display_name, **_kwargs):
        assert path.is_file()
        assert display_name == path.name
        uploaded.append(path)
        return {}

    monkeypatch.setattr(collector, "_upload_file", upload)
    result = await collector.upload_staged(tmp_path, base_url="https://library.example.test", api_token="")
    assert result.upload_errors == 0
    assert set(uploaded) == set(cards) | {tmp_path / row["local_path"] for row in rows}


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
