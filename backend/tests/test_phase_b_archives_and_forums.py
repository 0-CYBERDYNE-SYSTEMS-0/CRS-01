"""Phase B — archives, archived forums, and SSRF-safe page fetching.

Fully offline: the archive providers and the page fetcher are exercised
against injected fakes, and the autouse ``scratch_stores`` fixture disables
the three Phase B env gates. Nothing here touches the network.
"""
from __future__ import annotations

import pytest

from src.graph import kb
from src.graph.agreement import (
    independent_domains,
    is_synthesized_url,
    parse_wayback_url,
    registrable_domain,
    unwrap_archive_url,
)
from src.ingestion.research import archive_providers, orchestrator, page_fetcher
from src.ingestion.research.archive_providers import (
    InternetArchiveProvider,
    WaybackCDXProvider,
)
from src.ingestion.research.providers import ProviderResult, get_archive_providers

# 2011-06-01 12:34:56 UTC — a stable epoch to assert against.
_WAYBACK_TS = "20110601123456"
_WAYBACK_EPOCH = 1306931696  # 2011-06-01 12:34:56 UTC


# ---------------------------------------------------------------------------
# HTTP fakes (page_fetcher / archive_providers)
# ---------------------------------------------------------------------------


class _Resp:
    def __init__(self, status_code=200, body=b"", headers=None):
        self.status_code = status_code
        self._body = body
        if headers is None:
            headers = {"content-type": "text/html"} if status_code == 200 else {}
        self.headers = dict(headers)

    def iter_bytes(self):
        yield self._body

    def iter_raw(self, chunk_size=None):
        yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Client:
    """Minimal ``httpx.Client`` stand-in keyed by exact request URL."""

    def __init__(self, responses, calls):
        self._responses = responses
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url, headers=None):
        self.calls.append(url)
        return self._responses.get(url, _Resp(404))


class _JsonClient:
    """``httpx.Client`` stand-in that returns one JSON payload per call."""

    def __init__(self, payload, calls):
        self._payload = payload
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None):
        self.calls.append((url, params))
        payload = self._payload

        class _R:
            status_code = 200

            @staticmethod
            def json():
                return payload

        return _R()


# ---------------------------------------------------------------------------
# Component 1 — agreement.unwrap_archive_url / parse_wayback_url
# ---------------------------------------------------------------------------


def test_unwrap_wayback_original_and_modifier():
    url = f"https://web.archive.org/web/{_WAYBACK_TS}id_/http://www.overgrow.com/edge/showthread.php?t=1"
    assert unwrap_archive_url(url) == "http://www.overgrow.com/edge/showthread.php?t=1"
    assert (
        unwrap_archive_url("https://web.archive.org/web/20110601123456/http://x.test/a")
        == "http://x.test/a"
    )


def test_unwrap_scheme_less_captured_url_gets_http():
    url = "https://web.archive.org/web/20110601123456id_/www.overgrow.com/edge/x"
    assert unwrap_archive_url(url) == "http://www.overgrow.com/edge/x"


@pytest.mark.parametrize(
    "url",
    [
        "https://archive.ph/2020/https://www.icmag.com/threads/x",
        "https://archive.is/2020/https://www.icmag.com/threads/x",
        "https://archive.today/2020/https://www.icmag.com/threads/x",
        "https://archive.md/2020/https://www.icmag.com/threads/x",
        "https://archive.vn/2020/https://www.icmag.com/threads/x",
        "https://archive.fo/2020/https://www.icmag.com/threads/x",
        "https://archive.li/2020/https://www.icmag.com/threads/x",
    ],
)
def test_unwrap_archive_wrapper_hosts(url):
    assert unwrap_archive_url(url) == "https://www.icmag.com/threads/x"


def test_archive_org_primary_items_are_not_unwrapped():
    # /details and /stream are primary items, not wrappers around a target.
    for url in (
        "https://archive.org/details/some-book",
        "https://archive.org/stream/some-book/page/1",
    ):
        assert unwrap_archive_url(url) == url
        assert registrable_domain(url) == "archive.org"


def test_wayback_wrapping_a_synthesized_url_has_no_domain():
    url = "https://web.archive.org/web/20200101000000/tavily://answer/xyz"
    assert unwrap_archive_url(url) == "tavily://answer/xyz"
    # A provider pseudo-URL stays domain-less even behind a Wayback wrapper.
    assert registrable_domain(url) is None


def test_parse_wayback_url_round_trip():
    snapshot = (
        f"https://web.archive.org/web/{_WAYBACK_TS}id_/"
        "http://www.overgrow.com/edge/showthread.php?t=1"
    )
    original, wayback, epoch = parse_wayback_url(snapshot)
    assert original == "http://www.overgrow.com/edge/showthread.php?t=1"
    # The second element is the URL as given (modifiers intact), not a rewrite.
    assert wayback == snapshot
    assert epoch == _WAYBACK_EPOCH


def test_parse_wayback_url_rejects_non_wayback_and_bad_timestamp():
    assert parse_wayback_url("https://www.icmag.com/threads/x") is None
    parsed = parse_wayback_url("https://web.archive.org/web/99999999/http://x.test/a")
    assert parsed is not None
    assert parsed[2] is None  # unparseable timestamp, still a wayback URL


def test_registrable_domain_unwraps_archives():
    assert (
        registrable_domain(
            "https://web.archive.org/web/20110601123456id_/http://sub.www.overgrow.com/edge/x"
        )
        == "overgrow.com"
    )


def test_two_archived_forums_count_as_two_domains():
    urls = [
        "https://web.archive.org/web/20050101000000id_/http://www.overgrow.com/edge/a",
        "https://web.archive.org/web/20060101000000id_/https://www.icmag.com/threads/b",
    ]
    assert independent_domains(urls) == {"overgrow.com", "icmag.com"}


def test_archived_and_live_same_forum_is_one_domain():
    urls = [
        "https://web.archive.org/web/20050101000000id_/http://www.overgrow.com/edge/a",
        "https://www.overgrow.com/edge/b",
    ]
    assert independent_domains(urls) == {"overgrow.com"}


# ---------------------------------------------------------------------------
# Component 2 — SSRF guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "ftp://example.com/x",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://localhost/",
        "http://sub.localhost/",
        "http://foo.local/",
        "http://foo.internal/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://169.254.1.1/",
        "http://0.0.0.0/",
        "http://224.0.0.1/",
        "http://[::ffff:127.0.0.1]/",
        "http://user:pass@example.com/",
        "http://93.184.216.34:notaport/",
        "http://100.64.0.1/",
        "http://100.127.255.254/",
        "http://[::ffff:100.64.0.1]/",
    ],
)
def test_is_safe_fetch_url_rejects(url):
    assert page_fetcher.is_safe_fetch_url(url) is False


def test_is_safe_fetch_url_accepts_public_literal_ip():
    assert page_fetcher.is_safe_fetch_url("http://93.184.216.34/path") is True


# ---------------------------------------------------------------------------
# Component 2 — extraction
# ---------------------------------------------------------------------------


def test_extract_xenforo_post_author_and_body():
    html = (
        '<html><head><title>Blue Dream thread</title></head><body>'
        '<article data-author="alice">'
        '<time datetime="2011-06-01T00:00:00Z"></time>'
        '<div class="bbWrapper">Blue Dream is a cross of Blueberry and Haze.</div>'
        "</article></body></html>"
    )
    out = page_fetcher.extract_page_content("https://www.icmag.com/threads/x", html)
    assert out["author_handle"] == "alice"
    assert out["published_at"] == "2011-06-01T00:00:00Z"
    assert out["source_kind"] == "forum_thread"
    assert "Blueberry and Haze" in out["text"]


def test_extract_vbulletin_renders_author_prefix():
    html = (
        '<html><head><title>t</title></head><body>'
        '<div class="postcontent">'
        '<span class="bigusername">bob</span>'
        "Blue Dream is a cross of Blueberry and Haze. cannabis"
        "</div></body></html>"
    )
    out = page_fetcher.extract_page_content("https://www.rollitup.org/x", html)
    assert out["text"].startswith("bob: ")
    assert out["author_handle"] == "bob"


def test_extract_seedfinder_keeps_lineage_symbols():
    html = (
        '<html><head><title>Blue Dream</title></head><body>'
        '<div class="lineage"><div>Blueberry</div><div>×</div><div>Haze</div>'
        "<div>»»» Super Silver Haze</div></div></body></html>"
    )
    out = page_fetcher.extract_page_content(
        "https://seedfinder.eu/en/strain-info/blue-dream", html
    )
    assert out["source_kind"] == "lineage_db"
    assert "×" in out["text"]
    assert "»»»" in out["text"]


def test_extract_strips_wayback_toolbar():
    html = (
        "<!-- BEGIN WAYBACK TOOLBAR INSERT -->"
        '<div id="wm-ipp">wayback toolbar noise</div>'
        "<!-- END WAYBACK TOOLBAR INSERT -->"
        '<body><div class="postcontent">blue dream cannabis</div></body>'
    )
    out = page_fetcher.extract_page_content("https://www.icmag.com/x", html)
    assert "toolbar" not in out["text"]


def test_classify_source_kind():
    assert page_fetcher.classify_source_kind("tavily://answer/x") == "synthesized"
    assert page_fetcher.classify_source_kind("perplexity://answer/x") == "synthesized"
    assert page_fetcher.classify_source_kind("https://en.wikipedia.org/wiki/Cannabis") == "wiki"
    assert page_fetcher.classify_source_kind("https://www.icmag.com/threads/x") == "forum_thread"
    assert (
        page_fetcher.classify_source_kind(
            "https://web.archive.org/web/2011id_/http://www.overgrow.com/edge/x"
        )
        == "forum_archive"
    )
    assert (
        page_fetcher.classify_source_kind("https://seedfinder.eu/en/strain-info/x")
        == "lineage_db"
    )
    assert (
        page_fetcher.classify_source_kind("https://archive.org/details/x")
        == "archive_text"
    )
    assert page_fetcher.classify_source_kind("https://example.com/x") == "web"


# ---------------------------------------------------------------------------
# Component 2 — fetch_and_extract (offline, injected transport)
# ---------------------------------------------------------------------------


def test_fetch_disabled_returns_none(monkeypatch):
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "false")
    assert page_fetcher.fetch_and_extract("http://93.184.216.34/x") is None


def test_fetch_extracts_then_serves_from_cache(monkeypatch):
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    calls = []
    body = (
        b"<html><head><title>Page</title></head>"
        b"<body>cannabis strain lineage</body></html>"
    )
    responses = {"http://93.184.216.34/page": _Resp(200, body)}
    monkeypatch.setattr(
        page_fetcher.httpx, "Client", lambda **kw: _Client(responses, calls)
    )
    first = page_fetcher.fetch_and_extract("http://93.184.216.34/page")
    assert first["text"] == "cannabis strain lineage"
    second = page_fetcher.fetch_and_extract("http://93.184.216.34/page")
    assert second == first
    assert calls == ["http://93.184.216.34/page"]  # 2nd call served from cache


def test_fetch_follows_safe_redirect(monkeypatch):
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    calls = []
    responses = {
        "http://93.184.216.34/a": _Resp(301, b"", {"location": "http://93.184.216.34/b"}),
        "http://93.184.216.34/b": _Resp(
            200, b"<html><head><title>B</title></head><body>cannabis strain</body></html>"
        ),
    }
    monkeypatch.setattr(
        page_fetcher.httpx, "Client", lambda **kw: _Client(responses, calls)
    )
    out = page_fetcher.fetch_and_extract("http://93.184.216.34/a")
    assert out["text"] == "cannabis strain"
    assert calls == ["http://93.184.216.34/a", "http://93.184.216.34/b"]


def test_fetch_blocks_redirect_to_loopback(monkeypatch):
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    calls = []
    responses = {
        "http://93.184.216.34/start": _Resp(
            302, b"", {"location": "http://127.0.0.1/secret"}
        )
    }
    monkeypatch.setattr(
        page_fetcher.httpx, "Client", lambda **kw: _Client(responses, calls)
    )
    assert page_fetcher.fetch_and_extract("http://93.184.216.34/start") is None
    assert calls == ["http://93.184.216.34/start"]  # redirect never followed


def test_fetch_gives_up_on_redirect_loop(monkeypatch):
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    calls = []
    responses = {
        "http://93.184.216.34/a": _Resp(
            302, b"", {"location": "http://93.184.216.34/a"}
        )
    }
    monkeypatch.setattr(
        page_fetcher.httpx, "Client", lambda **kw: _Client(responses, calls)
    )
    assert page_fetcher.fetch_and_extract("http://93.184.216.34/a") is None
    assert len(calls) == page_fetcher.MAX_REDIRECTS + 1


# ---------------------------------------------------------------------------
# Component 3 — archive providers
# ---------------------------------------------------------------------------


def test_archive_providers_offline_by_default():
    assert get_archive_providers() == []
    assert WaybackCDXProvider().search("Blue Dream") == []
    assert InternetArchiveProvider().search("Blue Dream") == []


def test_get_archive_providers_respects_env(monkeypatch):
    monkeypatch.setenv("CRS_WAYBACK_CDX_ENABLED", "true")
    monkeypatch.setenv("CRS_INTERNET_ARCHIVE_ENABLED", "true")
    assert {p.name for p in get_archive_providers()} == {
        "wayback-cdx",
        "internet-archive",
    }
    monkeypatch.setenv("CRS_WAYBACK_CDX_ENABLED", "false")
    assert {p.name for p in get_archive_providers()} == {"internet-archive"}


def test_wayback_cdx_provider_builds_provenance(monkeypatch):
    monkeypatch.setenv("CRS_WAYBACK_CDX_ENABLED", "true")
    cdx_rows = [
        ["timestamp", "original", "statuscode", "mimetype"],
        [f"{_WAYBACK_TS}", "http://www.overgrow.com/edge/showthread.php?t=1", "200", "text/html"],
        ["20100101000000", "http://www.overgrow.com/edge/showthread.php?t=2", "200", "text/html"],
    ]
    calls = []
    monkeypatch.setattr(
        archive_providers.httpx,
        "Client",
        lambda **kw: _JsonClient(cdx_rows, calls),
    )
    fetched = []

    def fake_fetch(url):
        fetched.append(url)
        return {
            "url": url,
            "title": "Overgrow thread",
            "text": "Blue Dream is a cross of Blueberry and Haze. cannabis",
            "source_kind": "forum_archive",
            "author_handle": "alice",
            "published_at": "2011-06-01",
        }

    monkeypatch.setattr(page_fetcher, "fetch_and_extract", fake_fetch)
    results = WaybackCDXProvider(max_fetch=1).search("Blue Dream")
    assert len(results) == 1
    r = results[0]
    assert r.source_kind == "forum_archive"
    assert r.author_handle == "alice"
    assert r.published_at == "2011-06-01"
    assert r.url == (
        f"https://web.archive.org/web/{_WAYBACK_TS}/"
        "http://www.overgrow.com/edge/showthread.php?t=1"
    )
    assert r.wayback_url == r.url
    assert r.archived_at == _WAYBACK_EPOCH
    assert len(fetched) == 1  # max_fetch caps the page fetches


def test_wayback_cdx_provider_caps_at_max_fetch(monkeypatch):
    monkeypatch.setenv("CRS_WAYBACK_CDX_ENABLED", "true")
    cdx_rows = [["timestamp", "original", "statuscode", "mimetype"]]
    for i in range(8):
        cdx_rows.append(
            [f"2011060112345{i}", f"http://www.overgrow.com/edge/t{i}", "200", "text/html"]
        )
    monkeypatch.setattr(
        archive_providers.httpx, "Client", lambda **kw: _JsonClient(cdx_rows, [])
    )
    fetched = []
    monkeypatch.setattr(
        page_fetcher,
        "fetch_and_extract",
        lambda url: fetched.append(url)
        or {
            "url": url,
            "title": "t",
            "text": "cannabis strain",
            "source_kind": "forum_archive",
        },
    )
    results = WaybackCDXProvider(max_fetch=2).search("Blue Dream")
    assert len(results) == 2
    assert len(fetched) == 2


def test_internet_archive_provider_maps_docs(monkeypatch):
    monkeypatch.setenv("CRS_INTERNET_ARCHIVE_ENABLED", "true")
    payload = {
        "response": {
            "docs": [
                {
                    "identifier": "cannabis-breeding-1974",
                    "title": "Cannabis Breeding",
                    "creator": "R. Clarke",
                    "date": "1974-01-01",
                    "description": ["classic text"],
                    "subject": ["cannabis", "breeding"],
                }
            ]
        }
    }
    monkeypatch.setattr(
        archive_providers.httpx, "Client", lambda **kw: _JsonClient(payload, [])
    )
    results = InternetArchiveProvider().search("Blue Dream", limit=5)
    assert len(results) == 1
    r = results[0]
    assert r.source_kind == "archive_text"
    assert r.url == "https://archive.org/details/cannabis-breeding-1974"
    assert r.author_handle == "R. Clarke"
    assert r.published_at == "1974-01-01"
    assert "Cannabis Breeding" in r.snippet


# ---------------------------------------------------------------------------
# Component 4 — orchestrator wiring
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self, name, results=None):
        self.name = name
        self.results = results or []
        self.calls = []

    def search(self, query, limit=10):
        self.calls.append((query, limit))
        return list(self.results)


class _Primary:
    def __init__(self, name, results):
        self.name = name
        self.results = results
        self.calls = []

    def search(self, query, limit=10):
        self.calls.append(query)
        return list(self.results)


def test_archive_providers_run_only_at_depth_zero(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    archive = _Recorder(
        "fake-archive",
        [
            ProviderResult(
                title="Archived Overgrow",
                url=(
                    f"https://web.archive.org/web/{_WAYBACK_TS}/"
                    "http://www.overgrow.com/edge/x"
                ),
                snippet="Blue Dream cannabis strain lineage forum thread",
                source="fake-archive",
                source_kind="forum_archive",
                wayback_url=(
                    f"https://web.archive.org/web/{_WAYBACK_TS}/"
                    "http://www.overgrow.com/edge/x"
                ),
                archived_at=_WAYBACK_EPOCH,
            )
        ],
    )
    monkeypatch.setattr(orchestrator, "get_archive_providers", lambda: [archive])
    primary = _Primary(
        "fake-primary",
        [
            ProviderResult(
                title="Blue Dream cannabis strain",
                url="https://example.test/blue-dream",
                snippet=(
                    "Blue Dream is a cross of Blueberry and Haze. cannabis strain lineage"
                ),
                source="fake-primary",
            )
        ],
    )
    monkeypatch.setattr(orchestrator, "get_research_providers", lambda: [primary])

    orch = orchestrator.ResearchOrchestrator(max_depth=1)
    run = orch.run("Blue Dream")

    # Depth 0 consulted the archive provider exactly once; the depth-1
    # recursion into Blueberry/Haze did not.
    assert len(archive.calls) == 1
    assert any("overgrow" in s["url"] for s in run.sources_visited)
    archived = next(s for s in run.sources_visited if "overgrow" in s["url"])
    assert archived["source_kind"] == "forum_archive"


def test_thin_perplexity_citation_is_enriched_and_survives_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    monkeypatch.delenv("CRS_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("CRS_LLM_MODEL", raising=False)
    monkeypatch.setattr(orchestrator, "get_archive_providers", lambda: [])

    class _Pplx:
        name = "perplexity"

        def search(self, query, limit=10):
            return [
                ProviderResult(
                    title="Perplexity citation 1",
                    url="https://www.icmag.com/threads/blue-dream",
                    snippet="",
                    source="perplexity",
                )
            ]

    monkeypatch.setattr(
        page_fetcher,
        "fetch_and_extract",
        lambda url: {
            "url": url,
            "title": "Blue Dream thread",
            "text": (
                "Blue Dream is a cross of Blueberry and Haze. cannabis strain lineage"
            ),
            "source_kind": "forum_thread",
            "author_handle": "alice",
            "published_at": "2011-06-01",
        },
    )

    orch = orchestrator.ResearchOrchestrator(providers=[_Pplx()])
    run = orch.run("Blue Dream")

    assert any(
        c.parent_a == "Blueberry" and c.parent_b == "Haze"
        for c in run.lineage_claims
    )
    row = next(
        s
        for s in run.sources_visited
        if s["url"] == "https://www.icmag.com/threads/blue-dream"
    )
    assert row["author_handle"] == "alice"
    assert row["source_kind"] == "forum_thread"
    assert row["published_at"] == "2011-06-01"


def test_enrichment_is_bounded_by_max_page_fetches(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    monkeypatch.setattr(orchestrator, "get_archive_providers", lambda: [])
    fetched = []

    def fake_fetch(url):
        fetched.append(url)
        return {
            "url": url,
            "title": "t",
            "text": "cannabis strain lineage",
            "source_kind": "web",
        }

    monkeypatch.setattr(page_fetcher, "fetch_and_extract", fake_fetch)

    class _Many:
        name = "many"

        def search(self, query, limit=10):
            return [
                ProviderResult(
                    title=f"Page {i} cannabis",
                    url=f"https://example.test/{i}",
                    snippet="",
                    source="many",
                )
                for i in range(10)
            ]

    orch = orchestrator.ResearchOrchestrator(providers=[_Many()])
    orch.run("Blue Dream")
    assert len(fetched) == orchestrator.MAX_PAGE_FETCHES == 6


def test_enrichment_skipped_when_page_fetch_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "false")
    monkeypatch.setattr(orchestrator, "get_archive_providers", lambda: [])
    fetched = []
    monkeypatch.setattr(
        page_fetcher, "fetch_and_extract", lambda url: fetched.append(url)
    )

    class _Thin:
        name = "thin"

        def search(self, query, limit=10):
            return [
                ProviderResult(
                    title="Perplexity citation",
                    url="https://example.test/thin",
                    snippet="",
                    source="perplexity",
                )
            ]

    orchestrator.ResearchOrchestrator(providers=[_Thin()]).run("Blue Dream")
    assert fetched == []


# ---------------------------------------------------------------------------
# Component 4 — KB provenance persistence
# ---------------------------------------------------------------------------


def _run_with_archived_forum():
    archived = (
        f"https://web.archive.org/web/{_WAYBACK_TS}id_/"
        "http://www.overgrow.com/edge/showthread.php?t=1"
    )
    return {
        "query": "blue dream",
        "run_id": "prov-run",
        "started_at": 1,
        "completed_at": 2,
        "providers_used": ["wayback-cdx"],
        "sources_visited": [
            {
                "title": "Archived Overgrow",
                "url": archived,
                "engine": "wayback-cdx",
                "source_kind": "forum_archive",
                "author_handle": "alice",
                "published_at": "2011-06-01",
                "wayback_url": (
                    f"https://web.archive.org/web/{_WAYBACK_TS}/"
                    "http://www.overgrow.com/edge/showthread.php?t=1"
                ),
                "archived_at": _WAYBACK_EPOCH,
            }
        ],
        "lineage_claims": [
            {
                "child": "blue dream",
                "parent_a": "blueberry",
                "parent_b": "haze",
                "extra_parents": [],
                "source_url": archived,
                "source_title": "Archived Overgrow",
                "source_engine": "wayback-cdx",
                "snippet_excerpt": "Blue Dream = Blueberry × Haze",
                "confidence": 0.7,
                "raw_text": "",
            }
        ],
        "strain_meta": {},
    }


def test_upsert_source_classifies_and_records_wayback():
    archived = (
        f"https://web.archive.org/web/{_WAYBACK_TS}id_/"
        "http://www.overgrow.com/edge/showthread.php?t=1"
    )
    with kb.connect() as conn:
        kb.upsert_source(conn, "https://www.icmag.com/threads/x", "T", "test")
        kb.upsert_source(conn, archived, "Old", "test")
        conn.commit()
    rows = {s["url"]: s for s in kb.list_sources(limit=50)["sources"]}
    assert rows["https://www.icmag.com/threads/x"]["source_kind"] == "forum_thread"
    arch = rows[archived]
    assert arch["source_kind"] == "forum_archive"
    assert arch["wayback_url"] == archived
    assert arch["archived_at"] == _WAYBACK_EPOCH


def test_merge_persists_source_provenance():
    kb.merge_research_run(_run_with_archived_forum())
    archived = (
        f"https://web.archive.org/web/{_WAYBACK_TS}id_/"
        "http://www.overgrow.com/edge/showthread.php?t=1"
    )
    rows = {s["url"]: s for s in kb.list_sources(limit=50)["sources"]}
    row = rows[archived]
    assert row["source_kind"] == "forum_archive"
    assert row["author_handle"] == "alice"
    assert row["published_at"] == "2011-06-01"
    assert row["wayback_url"].startswith(
        f"https://web.archive.org/web/{_WAYBACK_TS}/"
    )
    assert row["archived_at"] == _WAYBACK_EPOCH


def test_edge_evidence_surfaces_observation_provenance():
    kb.merge_research_run(_run_with_archived_forum())
    # Resolve the gated parents as a curator would, materializing the edge.
    kb.resolve_parent("blueberry", name="Blueberry")
    kb.resolve_parent("haze", name="Haze")
    edges = kb.edge_evidence("blue-dream")
    assert edges
    obs = edges[0]["observations"]
    assert obs
    assert obs[0]["source_kind"] == "forum_archive"
    assert obs[0]["author_handle"] == "alice"
    assert obs[0]["published_at"] == "2011-06-01"
    assert obs[0]["wayback_url"].startswith(
        f"https://web.archive.org/web/{_WAYBACK_TS}/"
    )


def test_neighborhood_claim_node_carries_provenance():
    kb.merge_research_run(_run_with_archived_forum())
    kb.resolve_parent("blueberry", name="Blueberry")
    kb.resolve_parent("haze", name="Haze")
    nb = kb.get_neighborhood("blue-dream", depth=1)
    claims = [n for n in nb["nodes"] if n.get("type") == "Claim"]
    assert claims
    data = claims[0]["data"]
    assert data["source_kind"] == "forum_archive"
    assert data["author_handle"] == "alice"
    assert data["published_at"] == "2011-06-01"


# ---------------------------------------------------------------------------
# Regression — Issue 1: DNS rebinding is closed by pinning TCP to the
# validated IP (the hostname is never re-resolved on connect).
# ---------------------------------------------------------------------------


def test_pinned_backend_connects_to_validated_ip(monkeypatch):
    monkeypatch.setattr(
        page_fetcher, "_resolve_safe_ip", lambda host: "93.184.216.34"
    )
    recorded = {}

    def fake_connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        recorded["host"] = host
        recorded["port"] = port
        return "stream"

    monkeypatch.setattr(
        page_fetcher.httpcore.SyncBackend, "connect_tcp", fake_connect_tcp
    )
    backend = page_fetcher._PinnedSyncBackend()
    out = backend.connect_tcp("www.icmag.com", 443, timeout=5.0)
    assert out == "stream"
    # The raw hostname must NEVER reach the real connector; only the IP.
    assert recorded == {"host": "93.184.216.34", "port": 443}


def test_pinned_backend_raises_when_resolution_is_private(monkeypatch):
    monkeypatch.setattr(page_fetcher, "_resolve_safe_ip", lambda host: None)
    backend = page_fetcher._PinnedSyncBackend()
    with pytest.raises(page_fetcher.httpcore.ConnectError):
        backend.connect_tcp("rebind.example.com", 443)


def test_resolve_safe_ip_blocks_cgnat_resolution(monkeypatch):
    monkeypatch.setattr(
        page_fetcher.socket,
        "getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("100.64.0.5", 0))],
    )
    assert page_fetcher._resolve_safe_ip("evil.example.com") is None


def test_resolve_safe_ip_blocks_if_any_answer_is_private(monkeypatch):
    monkeypatch.setattr(
        page_fetcher.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (2, 1, 6, "", ("93.184.216.34", 0)),
            (2, 1, 6, "", ("10.0.0.1", 0)),
        ],
    )
    assert page_fetcher._resolve_safe_ip("mixed.example.com") is None


def test_resolve_safe_ip_returns_first_public_answer(monkeypatch):
    monkeypatch.setattr(
        page_fetcher.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (2, 1, 6, "", ("93.184.216.34", 0)),
            (2, 1, 6, "", ("8.8.8.8", 0)),
        ],
    )
    assert page_fetcher._resolve_safe_ip("good.example.com") == "93.184.216.34"


def test_resolve_safe_ip_blocks_literal_and_localhost():
    assert page_fetcher._resolve_safe_ip("127.0.0.1") is None
    assert page_fetcher._resolve_safe_ip("localhost") is None
    assert page_fetcher._resolve_safe_ip("host.internal") is None
    assert page_fetcher._resolve_safe_ip("93.184.216.34") == "93.184.216.34"


@pytest.mark.parametrize(
    "answer",
    ["127.0.0.1", "10.0.0.1", "100.64.0.1", "169.254.169.254", "::1"],
)
def test_pinned_backend_refuses_private_dns_answers(monkeypatch, answer):
    monkeypatch.setattr(
        page_fetcher.socket,
        "getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", (answer, 0))],
    )
    backend = page_fetcher._PinnedSyncBackend()
    with pytest.raises(page_fetcher.httpcore.ConnectError):
        backend.connect_tcp("rebind.example.com", 443)


# ---------------------------------------------------------------------------
# Regression — Issue 3: recursive archive unwrapping + synthesized detection.
# ---------------------------------------------------------------------------


def test_nested_wayback_unwraps_recursively_to_one_domain():
    url = (
        "https://web.archive.org/web/2020/"
        "https://web.archive.org/web/2010/https://leafly.com/x"
    )
    assert unwrap_archive_url(url) == "https://leafly.com/x"
    assert registrable_domain(url) == "leafly.com"
    # A nested capture and the live page are ONE voice, not two.
    assert independent_domains([url, "https://leafly.com/x"]) == {"leafly.com"}


def test_unwrap_archive_url_depth_is_bounded():
    url = "https://web.archive.org/web/2020/" * 8 + "https://leafly.com/x"
    out = unwrap_archive_url(url, max_depth=2)
    # Only two layers peeled; the call terminates and returns a string.
    assert isinstance(out, str)
    assert out.count("web.archive.org") == 6


def test_is_synthesized_url_unwraps_nested_wayback():
    wrapped = (
        "https://web.archive.org/web/2020/"
        "https://web.archive.org/web/2010/tavily://answer/xyz"
    )
    assert is_synthesized_url(wrapped) is True
    assert registrable_domain(wrapped) is None
    assert is_synthesized_url("perplexity://answer/xyz") is True
    assert is_synthesized_url("https://leafly.com/x") is False


def test_merge_refuses_wayback_wrapped_synthesized_url():
    arch = "https://web.archive.org/web/2020id_/tavily://answer/xyz"
    run = {
        "query": "ghost",
        "run_id": "synth-run",
        "started_at": 1,
        "completed_at": 2,
        "providers_used": ["wayback-cdx"],
        "sources_visited": [{"title": "Answer", "url": arch, "engine": "wayback-cdx"}],
        "lineage_claims": [
            {
                "child": "ghost",
                "parent_a": "blueberry",
                "parent_b": "haze",
                "extra_parents": [],
                "source_url": arch,
                "source_title": "Answer",
                "source_engine": "wayback-cdx",
                "snippet_excerpt": "Ghost = Blueberry x Haze",
                "confidence": 0.7,
                "raw_text": "",
            }
        ],
        "strain_meta": {},
    }
    kb.merge_research_run(run)
    with kb.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM strains").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM lineage_edges").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Regression — Issue 4: strict size cap, Content-Type guard, cache keys.
# ---------------------------------------------------------------------------


def test_fetch_rejects_binary_content_types(monkeypatch):
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    for content_type in (
        "application/pdf",
        "image/png",
        "video/mp4",
        "audio/mpeg",
        "application/octet-stream",
        "application/zip",
    ):
        responses = {
            "http://93.184.216.34/bin": _Resp(
                200, b"cannabis strain", {"content-type": content_type}
            )
        }
        monkeypatch.setattr(
            page_fetcher.httpx,
            "Client",
            lambda **kw: _Client(responses, []),
        )
        assert (
            page_fetcher.fetch_and_extract("http://93.184.216.34/bin") is None
        ), content_type


def test_fetch_rejects_missing_content_type(monkeypatch):
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    responses = {
        "http://93.184.216.34/blank": _Resp(200, b"cannabis strain", {})
    }
    monkeypatch.setattr(
        page_fetcher.httpx, "Client", lambda **kw: _Client(responses, [])
    )
    assert page_fetcher.fetch_and_extract("http://93.184.216.34/blank") is None


def test_fetch_allows_charset_parameter(monkeypatch):
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    responses = {
        "http://93.184.216.34/ok": _Resp(
            200,
            b"<html><body>cannabis strain</body></html>",
            {"content-type": "text/html; charset=utf-8"},
        )
    }
    monkeypatch.setattr(
        page_fetcher.httpx, "Client", lambda **kw: _Client(responses, [])
    )
    assert (
        page_fetcher.fetch_and_extract("http://93.184.216.34/ok")["text"]
        == "cannabis strain"
    )


class _BigStream:
    def __init__(self, total):
        self.total = total

    def iter_raw(self, chunk_size=16384):
        sent = 0
        while sent < self.total:
            n = min(chunk_size, self.total - sent)
            yield b"a" * n
            sent += n


def test_read_response_caps_memory_strictly():
    cap = page_fetcher.MAX_RESPONSE_BYTES
    out = page_fetcher._read_response(_BigStream(cap * 4))
    assert len(out) == cap  # never one byte over, regardless of stream size


def test_distinct_urls_do_not_share_cache_entry(monkeypatch):
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    calls = []
    responses = {
        "http://93.184.216.34/a-b": _Resp(
            200, b"<html><body>alpha cannabis strain</body></html>"
        ),
        "http://93.184.216.34/a_b": _Resp(
            200, b"<html><body>beta cannabis strain</body></html>"
        ),
    }
    monkeypatch.setattr(
        page_fetcher.httpx, "Client", lambda **kw: _Client(responses, calls)
    )
    first = page_fetcher.fetch_and_extract("http://93.184.216.34/a-b")
    second = page_fetcher.fetch_and_extract("http://93.184.216.34/a_b")
    assert first["text"] == "alpha cannabis strain"
    assert second["text"] == "beta cannabis strain"
    assert calls == ["http://93.184.216.34/a-b", "http://93.184.216.34/a_b"]


# ---------------------------------------------------------------------------
# Regression — Issue 5: CDX attempts (not successes) are bounded, and the
# cache key captures the effective collection limit / target domains.
# ---------------------------------------------------------------------------


def _cdx_payload(n=8):
    rows = [["timestamp", "original", "statuscode", "mimetype"]]
    for i in range(n):
        rows.append(
            [
                f"2011060112345{i}",
                f"http://www.overgrow.com/edge/t{i}",
                "200",
                "text/html",
            ]
        )
    return rows


def test_wayback_cdx_bounds_attempts_not_successes(monkeypatch):
    monkeypatch.setenv("CRS_WAYBACK_CDX_ENABLED", "true")
    monkeypatch.setattr(
        archive_providers.httpx,
        "Client",
        lambda **kw: _JsonClient(_cdx_payload(8), []),
    )
    attempts = []
    monkeypatch.setattr(
        page_fetcher,
        "fetch_and_extract",
        lambda url: attempts.append(url) or None,
    )
    results = WaybackCDXProvider(max_fetch=2).search("Blue Dream")
    assert results == []
    # Eight hits, all failing — but only max_fetch fetches were attempted.
    assert len(attempts) == 2


def test_wayback_cdx_cache_key_includes_max_fetch(monkeypatch):
    monkeypatch.setenv("CRS_WAYBACK_CDX_ENABLED", "true")
    calls = []
    monkeypatch.setattr(
        archive_providers.httpx,
        "Client",
        lambda **kw: _JsonClient(_cdx_payload(2), calls),
    )
    monkeypatch.setattr(page_fetcher, "fetch_and_extract", lambda url: None)
    WaybackCDXProvider(max_fetch=1).search("Blue Dream")
    assert len(calls) == len(archive_providers.DEFUNCT_FORUM_DOMAINS)
    # A different max_fetch must miss the cache and re-query the CDX server.
    WaybackCDXProvider(max_fetch=4).search("Blue Dream")
    assert len(calls) == 2 * len(archive_providers.DEFUNCT_FORUM_DOMAINS)


# ---------------------------------------------------------------------------
# Regression — Issue 6: Lucene metacharacters are escaped in the IA query.
# ---------------------------------------------------------------------------


def test_internet_archive_escapes_lucene_metacharacters(monkeypatch):
    monkeypatch.setenv("CRS_INTERNET_ARCHIVE_ENABLED", "true")
    calls = []
    monkeypatch.setattr(
        archive_providers.httpx,
        "Client",
        lambda **kw: _JsonClient({"response": {"docs": []}}, calls),
    )
    InternetArchiveProvider().search('Chem "91" (Skunk) \\ #5')
    params = dict(calls[0][1])
    q = params["q"]
    assert '\\"' in q  # escaped double quote
    assert "\\\\" in q  # escaped backslash
    assert "\\(" in q and "\\)" in q  # escaped parentheses
    assert "#5" in q  # '#' is not a Lucene metacharacter; left literal


def test_escape_lucene_helper():
    escaped = archive_providers._escape_lucene('a+b-c!d(e)f{g}h[i]j^k"l~m*n?o:p/q\\r&s|t')
    for ch in '\\+-!(){}[]^"~*?:/&|':
        assert "\\" + ch in escaped
    assert escaped.startswith("a\\+b\\-c")


# ---------------------------------------------------------------------------
# Regression — Issue 7: explicit provider injection never reaches for the
# network; injected archive providers run depth-0 only.
# ---------------------------------------------------------------------------


def _primary_subject_provider():
    return _Primary(
        "fake-primary",
        [
            ProviderResult(
                title="Blue Dream cannabis strain",
                url="https://example.test/blue-dream",
                snippet=(
                    "Blue Dream is a cross of Blueberry and Haze. cannabis strain lineage"
                ),
                source="fake-primary",
            )
        ],
    )


def test_injected_providers_do_not_pull_archive_providers(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "false")
    # Even with both archive flags ON, an injected-provider run must not
    # silently construct network archive providers.
    monkeypatch.setenv("CRS_WAYBACK_CDX_ENABLED", "true")
    monkeypatch.setenv("CRS_INTERNET_ARCHIVE_ENABLED", "true")
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        return []

    monkeypatch.setattr(orchestrator, "get_archive_providers", boom)
    orch = orchestrator.ResearchOrchestrator(providers=[_primary_subject_provider()])
    run = orch.run("Blue Dream")
    assert calls["n"] == 0
    assert not any("wayback-cdx" in s.get("engine", "") for s in run.sources_visited)
    assert not any("internet-archive" in s.get("engine", "") for s in run.sources_visited)


def test_injected_archive_providers_run_at_depth_zero_only(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "false")
    monkeypatch.setenv("CRS_WAYBACK_CDX_ENABLED", "true")
    monkeypatch.setenv("CRS_INTERNET_ARCHIVE_ENABLED", "true")

    def boom():  # must never be consulted when archive_providers is given
        raise AssertionError("get_archive_providers called despite injection")

    monkeypatch.setattr(orchestrator, "get_archive_providers", boom)
    archive = _Recorder(
        "fake-archive",
        [
            ProviderResult(
                title="Archived Overgrow",
                url=(
                    f"https://web.archive.org/web/{_WAYBACK_TS}/"
                    "http://www.overgrow.com/edge/x"
                ),
                snippet="Blue Dream cannabis strain lineage forum thread",
                source="fake-archive",
                source_kind="forum_archive",
            )
        ],
    )
    orch = orchestrator.ResearchOrchestrator(
        providers=[_primary_subject_provider()], archive_providers=[archive]
    )
    run = orch.run("Blue Dream")
    assert len(archive.calls) == 1
    assert any("overgrow" in s["url"] for s in run.sources_visited)


# ---------------------------------------------------------------------------
# Regression: archive-depth cap fails closed + Content-Encoding guard
# ---------------------------------------------------------------------------

def test_archive_depth_cap_fails_closed_for_synthesis_and_consensus():
    """Six Wayback wrappers around tavily:// exceed the depth cap; it must
    still fail closed (synthesized=True, domain=None, never minting a node)."""
    nested_synth = "tavily://answer/Over_Wrapped"
    for yr in ("2020", "2021", "2022", "2023", "2024", "2025"):
        nested_synth = f"https://web.archive.org/web/{yr}0101000000/{nested_synth}"
    assert is_synthesized_url(nested_synth) is True
    assert registrable_domain(nested_synth) is None
    assert independent_domains([nested_synth]) == set()

    # Over-nested wrapper around a real URL also fails closed (cannot count as archive.org).
    nested_real = "https://leafly.com/strains/blue-dream"
    for yr in ("2020", "2021", "2022", "2023", "2024", "2025"):
        nested_real = f"https://web.archive.org/web/{yr}0101000000/{nested_real}"
    assert is_synthesized_url(nested_real) is True
    assert registrable_domain(nested_real) is None


def test_content_encoding_compressed_response_is_refused(monkeypatch):
    """A server ignoring Accept-Encoding: identity and replying gzip/br
    must be rejected rather than decoded as UTF-8 garbage."""
    assert page_fetcher._content_encoding_allowed(None) is True
    assert page_fetcher._content_encoding_allowed("") is True
    assert page_fetcher._content_encoding_allowed("identity") is True
    assert page_fetcher._content_encoding_allowed("gzip") is False
    assert page_fetcher._content_encoding_allowed("br") is False
    assert page_fetcher._content_encoding_allowed("deflate") is False

    monkeypatch.setenv("CRS_PAGE_FETCH_ENABLED", "true")
    monkeypatch.setattr(page_fetcher, "is_safe_fetch_url", lambda _u: True)

    class _FakeResp:
        status_code = 200
        headers = {
            "content-type": "text/html; charset=utf-8",
            "content-encoding": "gzip",
        }

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_raw(self, chunk_size=16384):
            yield b"\x1f\x8b\x08\x00fake-gzip-bytes"

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return _FakeResp()

    monkeypatch.setattr(page_fetcher.httpx, "Client", _FakeClient)
    assert page_fetcher.fetch_and_extract("https://icmag.com/threads/gzipped.1") is None
