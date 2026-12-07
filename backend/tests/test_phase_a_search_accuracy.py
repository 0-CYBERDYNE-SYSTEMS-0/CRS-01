"""Phase A — search accuracy & forum/archive OSINT upgrade.

Six tightly scoped fixes, all exercised offline (fake providers / mocked
HTTP, tmp KB + provider-cache paths from conftest). No network, ever:

  1. `seen_tuples` dedupe keys on (child, parent-set, URL) so independent
     domains corroborate and a synthesized answer can't swallow them.
  2. cut/pheno `#\\d+` suffixes survive name cleaning.
  3. LLM extractor prefers an OpenAI-compatible endpoint and drops any row
     that does not anchor to the cited source text.
  4. synthesized-only evidence records observations but mints no strain node.
  5. SearXNG + curated forum/archive discovery + cannabis-scoped queries.
  6. (this file)
"""
from __future__ import annotations

import json

import pytest

from src.graph import kb
from src.graph.agreement import is_synthesized_url
from src.ingestion.research import orchestrator as orch_mod
from src.ingestion.research import providers as providers_mod
from src.ingestion.research import llm_extractor
from src.ingestion.research.extractor import (
    LineageClaim,
    _clean_name,
)
from src.ingestion.research.llm_extractor import LLMExtraction, _parse_response
from src.ingestion.research.orchestrator import (
    ResearchOrchestrator,
    ResearchRun,
    _claim_dedupe_key,
    _tuple_domain_counts,
    annotate_claim_tiers,
    claim_tier,
)
from src.ingestion.research.providers import (
    CANNABIS_ARCHIVE_DOMAINS,
    CANNABIS_FORUM_DOMAINS,
    CANNABIS_LINEAGE_DB_DOMAINS,
    PRIMARY_HISTORY_DOMAINS,
    ProviderResult,
    SearXNGProvider,
    TavilyProvider,
    get_research_providers,
)


# ===========================================================================
# 1. seen_tuples dedupe fix
# ===========================================================================

def _fresh_run(query="Subject") -> ResearchRun:
    return ResearchRun(query=query, run_id="r", started_at=0)


def test_two_independent_domains_survive_behind_synthesized_answer():
    """A synthesized tavily://answer first plus two real domains asserting
    the same tuple must all three survive — the two real domains are what
    lift the tuple to COMMUNITY_CONSENSUS."""
    run = _fresh_run()
    seen: set = set()
    claims = [
        LineageClaim("Subject", "Alpha", "Beta",
                     "tavily://answer/Subject", "Tavily answer", "tavily-answer"),
        LineageClaim("Subject", "Alpha", "Beta",
                     "https://icmag.com/thread/1", "Thread", "searxng"),
        LineageClaim("Subject", "Alpha", "Beta",
                     "https://overgrow.com/thread/2", "Thread", "searxng"),
    ]
    ResearchOrchestrator._ingest_claims(run, "Subject", claims, seen)

    assert len(run.lineage_claims) == 3
    counts = _tuple_domain_counts(run.lineage_claims)
    key = ("subject", frozenset({"alpha", "beta"}))
    # Synthesized pseudo-URL contributes no domain.
    assert counts[key] == 2
    assert claim_tier("Subject", "Alpha", "Beta", [], counts[key]) == (
        "COMMUNITY_CONSENSUS"
    )


def test_same_url_reversed_parent_order_dedupes_to_one():
    run = _fresh_run()
    seen: set = set()
    claims = [
        LineageClaim("Subject", "Alpha", "Beta", "https://icmag.com/x", "T", "searxng"),
        LineageClaim("Subject", "Beta", "Alpha", "https://icmag.com/x", "T", "searxng"),
    ]
    ResearchOrchestrator._ingest_claims(run, "Subject", claims, seen)
    assert len(run.lineage_claims) == 1


def test_different_children_same_parents_both_kept():
    """The old parents-only key dropped a second child's identical tuple."""
    run = _fresh_run(query="Child A")
    seen: set = set()
    claims = [
        LineageClaim("Child A", "Alpha", "Beta", "https://icmag.com/a", "T", "searxng"),
        LineageClaim("Child B", "Alpha", "Beta", "https://icmag.com/b", "T", "searxng"),
    ]
    ResearchOrchestrator._ingest_claims(run, "Child A", claims, seen)
    assert len(run.lineage_claims) == 2


def test_dedupe_key_collapses_url_case_and_whitespace():
    a = _claim_dedupe_key("Subject", ["Alpha", "Beta"], " https://ICMag.com/x ")
    b = _claim_dedupe_key("subject", ["beta", "alpha"], "https://icmag.com/x")
    assert a == b


# ===========================================================================
# 2. pheno `#\d+` preservation
# ===========================================================================

def test_pheno_numbers_survive_cleaning():
    assert _clean_name("Gorilla Glue #4") == "Gorilla Glue #4"
    assert _clean_name("Northern Lights #5") == "Northern Lights #5"
    assert _clean_name("Skunk #1") == "Skunk #1"
    assert _clean_name("Afghani #1") == "Afghani #1"
    # Trailing qualifiers still strip; articles still strip.
    assert _clean_name("the Northern Lights #5 strain") == "Northern Lights #5"
    assert _clean_name("a Skunk #1 cultivar") == "Skunk #1"


# ===========================================================================
# 3. LLM extractor — provider order + deterministic textual anchoring
# ===========================================================================

def _results(snippet, title="Source"):
    return [{
        "title": title,
        "url": "https://icmag.com/thread/1",
        "snippet": snippet,
        "source": "searxng",
    }]


def _row_json(parents, evidence="", child="Subject", idx=0):
    return json.dumps({
        "lineage": [{
            "child": child,
            "parents": parents,
            "evidence": evidence,
            "source_index": idx,
            "confidence": 0.8,
        }]
    })


def test_grounded_row_is_kept():
    out = _parse_response(
        _row_json(["Alpha", "Beta"], evidence="Alpha x Beta"),
        "Subject",
        _results("Subject is Alpha × Beta, a cannabis hybrid."),
    )
    assert len(out.lineage) == 1
    assert out.lineage[0]["parents"] == ["Alpha", "Beta"]
    assert out.lineage[0]["source_url"] == "https://icmag.com/thread/1"


def test_hallucinated_parent_is_dropped():
    out = _parse_response(
        _row_json(["Alpha", "Ghost Strain"], evidence="Alpha x Ghost Strain"),
        "Subject",
        _results("Subject is Alpha × Beta, a cannabis hybrid."),
    )
    assert out.lineage == []


def test_fabricated_evidence_is_dropped():
    out = _parse_response(
        _row_json(
            ["Alpha", "Beta"],
            evidence="Quantum entanglement governs the meristem entirely",
        ),
        "Subject",
        _results("Subject is Alpha × Beta, a cannabis hybrid."),
    )
    assert out.lineage == []


def test_hyphen_and_space_variants_anchor():
    # Parent "AK-47" cited where the source writes "AK47".
    out = _parse_response(
        _row_json(["AK-47"], evidence="AK47 is a cannabis strain", child="AK47"),
        "Subject",
        _results("AK47 is a cannabis strain.", title="AK47 lineage"),
    )
    assert len(out.lineage) == 1
    assert out.lineage[0]["parents"] == ["AK-47"]


def test_llm_config_prefers_crs_then_openai_then_openrouter(monkeypatch):
    monkeypatch.setenv("CRS_LLM_API_KEY", "sk-crs")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or")
    monkeypatch.delenv("CRS_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("CRS_LLM_MODEL", raising=False)

    base_url, api_key, model = llm_extractor._provider_config()
    assert api_key == "sk-crs"
    assert base_url == "https://api.openai.com/v1"
    assert model == "gpt-4o-mini"
    assert llm_extractor.llm_configured() is True


def test_llm_config_openrouter_default_base_url(monkeypatch):
    monkeypatch.delenv("CRS_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.delenv("CRS_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("CRS_LLM_MODEL", raising=False)

    base_url, api_key, model = llm_extractor._provider_config()
    assert api_key == "sk-or-test"
    assert base_url == "https://openrouter.ai/api/v1"
    assert model == "gpt-4o-mini"
    assert llm_extractor.llm_configured() is True


def test_crs_llm_base_url_and_model_respected(monkeypatch):
    monkeypatch.delenv("CRS_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("CRS_LLM_BASE_URL", "http://localhost:11434/v1/")
    monkeypatch.setenv("CRS_LLM_MODEL", "llama3.1")

    base_url, api_key, model = llm_extractor._provider_config()
    assert base_url == "http://localhost:11434/v1"
    assert api_key == ""
    assert model == "llama3.1"
    assert llm_extractor.llm_configured() is True


# ===========================================================================
# 4. synthesized-only evidence mints no strain node
# ===========================================================================

def _merge(run_id, query, sources_visited, claims):
    kb.merge_research_run({
        "query": query,
        "run_id": run_id,
        "started_at": 1,
        "completed_at": 2,
        "providers_used": ["t"],
        "sources_visited": sources_visited,
        "lineage_claims": claims,
        "strain_meta": {},
    })


def _observations(child):
    with kb.connect() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM lineage_sources WHERE child_slug=?", (child,)
            ).fetchall()
        ]


def test_synthesized_only_records_observation_without_strain():
    with kb.connect() as conn:
        kb.upsert_strain(conn, "Alpha")

    _merge(
        "syn-1",
        "ghostline",
        [{"title": "Tavily answer", "url": "tavily://answer/ghostline",
          "engine": "tavily-answer"}],
        [{
            "child": "ghostline", "parent_a": "Alpha", "parent_b": "",
            "extra_parents": [], "source_url": "tavily://answer/ghostline",
            "source_title": "Tavily answer", "source_engine": "tavily-answer",
            "snippet_excerpt": "ghostline = Alpha", "confidence": 0.7,
            "raw_text": "",
        }],
    )

    # Raw evidence is on file (append-only audit trace)…
    obs = _observations("ghostline")
    assert len(obs) == 1
    assert obs[0]["source_url"] == "tavily://answer/ghostline"
    # …but no strain node was minted for the synthesized-only child,
    # and the subject fallback did not materialize it either.
    assert kb.get_strain("ghostline") is None
    # Derived aggregates handle the row with no strain backing it cleanly.
    assert kb.stats()["node_types"]["Strain"] == 1  # only the known parent
    assert kb.get_strain("alpha") is not None


def test_mixed_real_and_synthesized_creates_only_real_strain():
    with kb.connect() as conn:
        kb.upsert_strain(conn, "Alpha")

    real_url = "https://icmag.com/mixline"
    _merge(
        "syn-2",
        "mixline",
        [{"title": "Forum", "url": real_url, "engine": "searxng"}],
        [
            # Synthesized claim for one child…
            {
                "child": "synonly", "parent_a": "Alpha", "parent_b": "",
                "extra_parents": [], "source_url": "tavily://answer/mixline",
                "source_title": "Answer", "source_engine": "tavily-answer",
                "snippet_excerpt": "synonly = Alpha", "confidence": 0.6,
                "raw_text": "",
            },
            # …and a real claim for the subject, same run.
            {
                "child": "mixline", "parent_a": "Alpha", "parent_b": "",
                "extra_parents": [], "source_url": real_url,
                "source_title": "Forum", "source_engine": "searxng",
                "snippet_excerpt": "mixline = Alpha", "confidence": 0.8,
                "raw_text": "",
            },
        ],
    )

    assert kb.get_strain("mixline") is not None   # real URL materialized it
    assert kb.get_strain("synonly") is None       # synthesized did not
    assert len(_observations("synonly")) == 1


def test_subject_fallback_kept_when_urls_empty():
    """Unit-test shape (no URLs at all) keeps the metadata-only subject."""
    _merge("syn-3", "lonely-subject", [], [])
    assert kb.get_strain("lonely-subject") is not None


# ===========================================================================
# 5a. SearXNGProvider
# ===========================================================================

class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeClient:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None, **kwargs):
        _FakeClient.calls.append(("GET", url, params))
        return _FakeClient.handler("GET", url, params, None)

    def post(self, url, headers=None, json=None, **kwargs):
        _FakeClient.calls.append(("POST", url, json))
        return _FakeClient.handler("POST", url, json, headers)


def _patch_httpx(monkeypatch, handler):
    _FakeClient.calls = []
    _FakeClient.handler = handler
    monkeypatch.setattr(providers_mod.httpx, "Client", _FakeClient)
    return _FakeClient.calls


def test_searxng_search_parses_results(monkeypatch):
    def handler(method, url, params, headers):
        assert method == "GET"
        assert url.endswith("/search")
        assert params["format"] == "json"
        assert params["categories"] == "general"
        return _FakeResponse(200, {
            "results": [
                {"title": "ICMag thread", "url": "https://icmag.com/x",
                 "content": "Alpha x Beta", "score": 0.9},
                {"title": "No URL", "url": "", "content": "ignored"},
            ]
        })

    _patch_httpx(monkeypatch, handler)
    p = SearXNGProvider("http://searx.local")
    results = p.search("Subject", limit=5)
    assert len(results) == 1
    assert results[0].title == "ICMag thread"
    assert results[0].snippet == "Alpha x Beta"
    assert results[0].score == 0.9
    assert results[0].source == "searxng"


def test_searxng_forums_runs_two_site_sweeps_and_dedupes(monkeypatch):
    def handler(method, url, params, headers):
        # Same URL returned for both batches — dedupe must collapse it.
        return _FakeResponse(200, {
            "results": [{
                "title": "Thread", "url": "https://icmag.com/thread/1",
                "content": "Alpha x Beta", "score": 0.5,
            }]
        })

    calls = _patch_httpx(monkeypatch, handler)
    p = SearXNGProvider("http://searx.local")
    results = p.search_forums("Subject", limit=8)
    assert len(results) == 1
    assert len(calls) == 2  # exactly the two batches
    queries = [c[2]["q"] for c in calls]
    assert any("site:icmag.com" in q for q in queries)
    assert any("site:rollitup.org" in q for q in queries)


def test_searxng_cache_hit_skips_http(monkeypatch):
    def handler(method, url, params, headers):
        return _FakeResponse(200, {
            "results": [{"title": "T", "url": "https://icmag.com/a",
                         "content": "x", "score": 1.0}]
        })

    calls = _patch_httpx(monkeypatch, handler)
    p = SearXNGProvider("http://searx.local")
    first = p.search("Blue Dream", limit=3)
    second = p.search("Blue Dream", limit=3)
    assert first and second
    assert len(calls) == 1  # cache hit skipped the second HTTP call


def test_searxng_degrades_gracefully_on_error(monkeypatch):
    def handler(method, url, params, headers):
        raise RuntimeError("connection refused")

    _patch_httpx(monkeypatch, handler)
    p = SearXNGProvider("http://searx.local")
    assert p.search("Subject", limit=3) == []
    assert p.search_forums("Subject", limit=3) == []


def test_searxng_auth_header_forms():
    p = SearXNGProvider("http://x", auth_header="X-API-Key: secret")
    assert p._headers()["X-API-Key"] == "secret"
    p2 = SearXNGProvider("http://x", auth_header="Bearer tok")
    assert p2._headers()["Authorization"] == "Bearer tok"
    p3 = SearXNGProvider("http://x", auth_header="rawtoken")
    assert p3._headers()["Authorization"] == "Bearer rawtoken"


def test_research_providers_include_searxng_when_configured(monkeypatch):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    monkeypatch.setenv("SEARXNG_URL", "http://searx.local")

    names = [p.name for p in get_research_providers()]
    assert "searxng" in names
    assert names.index("searxng") < names.index("duckduckgo")

    monkeypatch.delenv("SEARXNG_URL", raising=False)
    assert "searxng" not in [p.name for p in get_research_providers()]


def test_curated_domain_constants_are_consistent():
    assert "icmag.com" in CANNABIS_FORUM_DOMAINS
    assert "seedfinder.eu" in CANNABIS_LINEAGE_DB_DOMAINS
    assert "web.archive.org" in CANNABIS_ARCHIVE_DOMAINS
    assert PRIMARY_HISTORY_DOMAINS == (
        CANNABIS_FORUM_DOMAINS
        + CANNABIS_LINEAGE_DB_DOMAINS
        + CANNABIS_ARCHIVE_DOMAINS
    )


# ===========================================================================
# 5b. TavilyProvider.search_domains
# ===========================================================================

def test_tavily_search_domains_passes_include_domains_and_uses_raw_content(monkeypatch):
    captured = {}

    def handler(method, url, body, headers):
        captured["body"] = body
        return _FakeResponse(200, {
            "results": [{
                "title": "Thread",
                "url": "https://icmag.com/thread/9",
                "content": "short teaser",
                "raw_content": "<p>Long body about Alpha and Beta</p>",
                "score": 0.42,
            }]
        })

    calls = _patch_httpx(monkeypatch, handler)
    p = TavilyProvider("tvly-key")
    results = p.search_domains("Subject lineage", ["icmag.com", "overgrow.com"], limit=5)

    assert len(calls) == 1 and calls[0][0] == "POST"
    body = captured["body"]
    assert body["include_domains"] == ["icmag.com", "overgrow.com"]
    assert body["include_answer"] is False
    assert body["search_depth"] == "advanced"
    assert body["include_raw_content"] is True

    assert len(results) == 1
    # raw_content is richer than content → cleaned excerpt wins.
    assert results[0].snippet == "Long body about Alpha and Beta"
    assert results[0].score == 0.42


def test_tavily_search_domains_falls_back_to_content(monkeypatch):
    def handler(method, url, body, headers):
        return _FakeResponse(200, {
            "results": [{
                "title": "T", "url": "https://icmag.com/t",
                "content": "the teaser", "raw_content": "", "score": 0.1,
            }]
        })

    _patch_httpx(monkeypatch, handler)
    p = TavilyProvider("tvly-key")
    results = p.search_domains("q", ["icmag.com"], limit=3)
    assert results[0].snippet == "the teaser"


# ===========================================================================
# 5c. Orchestrator — scoped queries, sweeps, LLM fallback
# ===========================================================================

class _RecordingProvider:
    """Fake provider that records the queries it is asked for."""

    def __init__(self, name, results=None):
        self.name = name
        self._results = results or []
        self.queries = []

    def search(self, query, limit=8):
        self.queries.append(query)
        return list(self._results)


class _SweepProvider(_RecordingProvider):
    def __init__(self, name):
        super().__init__(name)
        self.forum_calls = []
        self.domain_calls = []

    def search_forums(self, query, limit=8):
        self.forum_calls.append((query, limit))
        return []

    def search_domains(self, query, domains, limit=8, include_raw_content=True):
        self.domain_calls.append((query, tuple(domains), limit))
        return []


def test_web_providers_get_scoped_query_wikipedia_bare():
    tavily_like = _RecordingProvider(
        "tavily",
        [ProviderResult(
            title="Subject (cannabis)",
            url="https://example.test/subject",
            snippet="Subject is Alpha × Beta, a cannabis strain.",
            source="tavily",
        )],
    )
    wiki_like = _RecordingProvider("wikipedia", [])

    orch = ResearchOrchestrator(providers=[tavily_like, wiki_like], max_depth=0)
    run = orch.run("Subject")

    assert run.error is None
    assert tavily_like.queries[0] == "Subject cannabis strain lineage genetics"
    assert wiki_like.queries[0] == "Subject"


def test_depth_zero_invokes_forum_and_domain_sweeps():
    sweep = _SweepProvider("searxng")
    orch = ResearchOrchestrator(providers=[sweep], max_depth=0)
    run = orch.run("Subject")
    assert run.error is None

    assert sweep.forum_calls and sweep.forum_calls[0][0] == "Subject"
    assert sweep.domain_calls
    query, domains, _limit = sweep.domain_calls[0]
    assert domains == PRIMARY_HISTORY_DOMAINS
    assert "lineage genetics parents cross" in query


def test_sweeps_not_run_below_depth_zero():
    """Sweeps are a subject-level (depth 0) concern only."""
    class DepthGuard(_SweepProvider):
        pass

    sweep = DepthGuard("searxng")
    orch = ResearchOrchestrator(providers=[sweep], max_depth=1)
    # Only depth 0 exists because the provider never yields a parent.
    orch.run("Subject")
    assert len(sweep.forum_calls) == 1


def test_llm_used_on_zero_parents_fallback(monkeypatch, tmp_path):
    subject_url = "https://example.test/subject"
    fallback_url = "https://icmag.com/fallback-thread"

    class FallbackProvider:
        name = "searxng"

        def search(self, query, limit=8):
            if "parents lineage genetics cross" in query:
                return [ProviderResult(
                    title="ICMag lineage thread",
                    url=fallback_url,
                    snippet="Subject is a cannabis strain discussed here.",
                    source="searxng",
                )]
            return [ProviderResult(
                title="Subject overview",
                url=subject_url,
                snippet="Subject is a cannabis strain page with no lineage stated.",
                source="searxng",
            )]

    base, parents, _ = "X", ["Alpha", "Beta"], None
    calls = {"n": 0}

    def fake_llm(query, results, timeout=45.0):
        calls["n"] += 1
        if calls["n"] == 1:
            return LLMExtraction(lineage=[], metadata={}, model="m", usage={})
        return LLMExtraction(
            lineage=[{
                "child": "Subject",
                "parents": ["Alpha", "Beta"],
                "source_url": fallback_url,
                "source_title": "ICMag lineage thread",
                "source_engine": "searxng",
                "snippet_excerpt": "Subject is Alpha × Beta",
                "confidence": 0.8,
                "parent_roles": {},
            }],
            metadata={},
            model="m",
            usage={"total_tokens": 5},
        )

    monkeypatch.setattr(orch_mod, "llm_configured", lambda: True)
    monkeypatch.setattr(orch_mod, "extract_with_llm", fake_llm)

    orch = ResearchOrchestrator(providers=[FallbackProvider()], max_depth=0)
    run = orch.run("Subject")

    assert run.error is None
    assert calls["n"] == 2  # main pass + targeted fallback
    assert len(run.lineage_claims) == 1
    claim = run.lineage_claims[0]
    assert (claim.parent_a, claim.parent_b) == ("Alpha", "Beta")
    assert claim.source_url == fallback_url
    # Fallback evidence persisted to raw_dir for chain-of-custody.
    from pathlib import Path
    raw_files = list(Path(run.raw_dir).glob("*.json"))
    assert len(raw_files) >= 2


def test_llm_not_used_on_fallback_when_unconfigured(monkeypatch, tmp_path):
    """Without a key the fallback still runs, regex-only."""
    fallback_url = "https://icmag.com/fallback-thread"

    class FallbackProvider:
        name = "searxng"

        def search(self, query, limit=8):
            if "parents lineage genetics cross" in query:
                return [ProviderResult(
                    title="ICMag thread",
                    url=fallback_url,
                    snippet="Subject is a cross of Gamma × Delta, a cannabis strain.",
                    source="searxng",
                )]
            return [ProviderResult(
                title="Subject overview",
                url="https://example.test/subject",
                snippet="Subject is a cannabis strain page.",
                source="searxng",
            )]

    monkeypatch.setattr(orch_mod, "llm_configured", lambda: False)

    orch = ResearchOrchestrator(providers=[FallbackProvider()], max_depth=0)
    run = orch.run("Subject")

    assert run.error is None
    assert run.llm_usage == {}
    assert any(
        c.parent_a == "Gamma" and c.parent_b == "Delta"
        for c in run.lineage_claims
    )


def test_synthesized_url_helper():
    assert is_synthesized_url("tavily://answer/x")
    assert is_synthesized_url("perplexity://answer/y")
    assert not is_synthesized_url("https://icmag.com/x")


# ===========================================================================
# Codex re-verification regressions
#
# Each group below pins one of the six issues found in independent review.
# ===========================================================================

# --- Issue 1: no orphan edges / conflicts for unmaterialized children ------

def test_synthesized_observation_makes_no_orphan_edge_or_conflict():
    """A synthesized row for a NON-materialized child must never derive a
    lineage_edges row or surface in strain_conflicts(), even when its parent
    is a real strain (so the parent gate is not what suppresses it)."""
    with kb.connect() as conn:
        kb.upsert_strain(conn, "Alpha")
        kb.upsert_strain(conn, "Beta")

    _merge(
        "syn-orphan",
        "ghostline",
        [{"title": "Answer", "url": "tavily://answer/ghostline",
          "engine": "tavily-answer"}],
        [{
            "child": "ghostline", "parent_a": "Alpha", "parent_b": "Beta",
            "extra_parents": [], "source_url": "tavily://answer/ghostline",
            "source_title": "Answer", "source_engine": "tavily-answer",
            "snippet_excerpt": "ghostline = Alpha × Beta", "confidence": 0.7,
        }],
    )

    assert kb.get_strain("ghostline") is None
    with kb.connect() as conn:
        orphan_edges = conn.execute(
            "SELECT * FROM lineage_edges WHERE child_slug='ghostline'"
        ).fetchall()
    assert orphan_edges == []
    assert kb.strain_conflicts("ghostline") == []
    # Raw evidence remains append-only (one pairwise row per parent).
    assert len(_observations("ghostline")) == 2


def test_real_observation_still_derives_edge_control():
    """Control for Issue 1: a materialized child with a real URL still
    produces its lineage_edges row."""
    with kb.connect() as conn:
        kb.upsert_strain(conn, "Alpha")

    _merge(
        "real-control",
        "realline",
        [{"title": "Forum", "url": "https://icmag.com/realline", "engine": "searxng"}],
        [{
            "child": "realline", "parent_a": "Alpha", "parent_b": "",
            "extra_parents": [], "source_url": "https://icmag.com/realline",
            "source_title": "Forum", "source_engine": "searxng",
            "snippet_excerpt": "realline = Alpha", "confidence": 0.8,
        }],
    )
    assert kb.get_strain("realline") is not None
    with kb.connect() as conn:
        edges = conn.execute(
            "SELECT * FROM lineage_edges WHERE child_slug='realline'"
        ).fetchall()
    assert len(edges) == 1


# --- Issue 2: subject fallback must not be vouched by unrelated URLs -------

def test_unrelated_real_url_does_not_materialize_synthesized_subject():
    """Subject has only a synthesized claim, but sources_visited carries a
    real URL for a DIFFERENT strain → subject must not be minted."""
    with kb.connect() as conn:
        kb.upsert_strain(conn, "Alpha")

    _merge(
        "syn-subject",
        "syntheticsubject",
        [{"title": "Other strain", "url": "https://icmag.com/other-strain",
          "engine": "searxng"}],
        [{
            "child": "syntheticsubject", "parent_a": "Alpha", "parent_b": "",
            "extra_parents": [], "source_url": "tavily://answer/syntheticsubject",
            "source_title": "Answer", "source_engine": "tavily-answer",
            "snippet_excerpt": "syntheticsubject = Alpha", "confidence": 0.7,
        }],
    )
    assert kb.get_strain("syntheticsubject") is None


def test_subject_claim_with_real_url_does_materialize_control():
    """Control for Issue 2: a real claim targeting the subject mints it."""
    with kb.connect() as conn:
        kb.upsert_strain(conn, "Alpha")

    _merge(
        "real-subject",
        "realsubject",
        [{"title": "Forum", "url": "https://icmag.com/realsubject",
          "engine": "searxng"}],
        [{
            "child": "realsubject", "parent_a": "Alpha", "parent_b": "",
            "extra_parents": [], "source_url": "https://icmag.com/realsubject",
            "source_title": "Forum", "source_engine": "searxng",
            "snippet_excerpt": "realsubject = Alpha", "confidence": 0.8,
        }],
    )
    assert kb.get_strain("realsubject") is not None


def test_no_subject_claim_all_synthesized_sources_skips_subject():
    _merge(
        "syn-noclaim",
        "noclaimsubject",
        [{"title": "Answer", "url": "tavily://answer/noclaimsubject",
          "engine": "tavily-answer"}],
        [],
    )
    assert kb.get_strain("noclaimsubject") is None


def test_no_subject_claim_real_source_materializes_subject():
    _merge(
        "real-noclaim",
        "visitsubject",
        [{"title": "Page", "url": "https://icmag.com/visitsubject",
          "engine": "searxng"}],
        [],
    )
    assert kb.get_strain("visitsubject") is not None


# --- Issue 3: boundary-aware anchoring, distinguishing tokens, evidence ----

def test_og_name_anchored_at_boundary_only():
    assert llm_extractor._name_anchored("OG", "OG Kush is a classic staple") is True
    # Must NOT match inside another word.
    assert llm_extractor._name_anchored("OG", "read my blog about growing") is False


def test_chemdawg_d_requires_the_distinguishing_token():
    assert llm_extractor._name_anchored("Chemdawg D", "Chemdawg is legendary") is False
    assert llm_extractor._name_anchored("Chemdawg D", "Chemdawg D is legendary") is True


def test_variant_parent_names_accepted_when_present():
    for name, snippet in [
        ("AK-47", "AK-47 is a sativa"),
        ("Northern Lights #5", "Northern Lights #5 is potent"),
        ("Chem '91", "Chem '91 is a chemdog cut"),
    ]:
        out = _parse_response(
            _row_json([name], evidence=snippet),
            "Subject",
            _results(f"Subject: {snippet}"),
        )
        assert len(out.lineage) == 1, name
        assert out.lineage[0]["parents"] == [name]


def test_empty_evidence_row_is_rejected():
    for blank in ("", "   ", "\n"):
        out = _parse_response(
            _row_json(["Alpha", "Beta"], evidence=blank),
            "Subject",
            _results("Subject is Alpha × Beta, a cannabis hybrid."),
        )
        assert out.lineage == []


def test_short_distinguishing_token_mismatch_rejected():
    # "G13" must not be satisfied by an unrelated trailing digit elsewhere.
    assert llm_extractor._name_anchored("G13", "G13 is a hashplant") is True
    assert llm_extractor._name_anchored("G13", "G 13 is not it") is False
    assert llm_extractor._name_anchored("SK1", "the SK1 cut") is True
    assert llm_extractor._name_anchored("SK1", "aSK1b") is False


# --- Issue 4: order-independent full parent-set claim-time consensus -------

def test_reversed_parent_order_pools_domains_for_consensus():
    payload = {"lineage_claims": [
        {"child": "Subject", "parent_a": "Alpha", "parent_b": "Beta",
         "source_url": "https://leafly.com/a"},
        {"child": "Subject", "parent_a": "Beta", "parent_b": "Alpha",
         "source_url": "https://icmag.com/b"},
    ], "disagreements": []}
    annotate_claim_tiers(payload)
    assert all(c["tier"] == "COMMUNITY_CONSENSUS" for c in payload["lineage_claims"])


def test_extra_parents_keep_distinct_tuples_from_pooling():
    payload = {"lineage_claims": [
        {"child": "Subject", "parent_a": "Alpha", "parent_b": "Beta",
         "extra_parents": ["Gamma"], "source_url": "https://leafly.com/a"},
        {"child": "Subject", "parent_a": "Alpha", "parent_b": "Beta",
         "extra_parents": ["Delta"], "source_url": "https://icmag.com/b"},
    ], "disagreements": []}
    annotate_claim_tiers(payload)
    assert all(c["tier"] == "ANECDOTAL" for c in payload["lineage_claims"])


def test_three_way_set_order_insensitive_consensus():
    """A × B × C and C × B × A are the SAME assertion → pool."""
    payload = {"lineage_claims": [
        {"child": "Subject", "parent_a": "Alpha", "parent_b": "Beta",
         "extra_parents": ["Gamma"], "source_url": "https://leafly.com/a"},
        {"child": "Subject", "parent_a": "Gamma", "parent_b": "Beta",
         "extra_parents": ["Alpha"], "source_url": "https://icmag.com/b"},
    ], "disagreements": []}
    annotate_claim_tiers(payload)
    assert all(c["tier"] == "COMMUNITY_CONSENSUS" for c in payload["lineage_claims"])


# --- Issue 5: complete provider cache keys ---------------------------------

def _one_result_handler(url="https://icmag.com/cached"):
    def handler(method, url_, params, headers):
        return _FakeResponse(200, {
            "results": [{"title": "T", "url": url, "content": "x", "score": 1.0}]
        })
    return handler


def test_searxng_search_cache_key_varies_by_url_and_engines(monkeypatch):
    calls = _patch_httpx(monkeypatch, _one_result_handler())

    p1 = SearXNGProvider("http://a.local")
    p1.search("cachecfg", limit=3)
    p1.search("cachecfg", limit=3)  # same config → cache hit
    assert len(calls) == 1

    p2 = SearXNGProvider("http://b.local")  # different base URL → miss
    p2.search("cachecfg", limit=3)
    assert len(calls) == 2

    p3 = SearXNGProvider("http://a.local", engines="google")  # engines differ → miss
    p3.search("cachecfg", limit=3)
    assert len(calls) == 3

    # Base-URL normalization: credentials + query must not change identity.
    p4 = SearXNGProvider("http://user:pw@a.local/?x=1#frag")
    p4.search("cachecfg", limit=3)
    assert len(calls) == 3  # same normalized URL as p1 → cache hit


def test_searxng_forums_cache_key_varies_by_url(monkeypatch):
    calls = _patch_httpx(monkeypatch, _one_result_handler("https://icmag.com/thread/c"))

    p1 = SearXNGProvider("http://a.local")
    p1.search_forums("cacheforum", limit=4)   # 2 site-sweep GETs
    p1.search_forums("cacheforum", limit=4)   # cache hit
    assert len(calls) == 2

    p2 = SearXNGProvider("http://b.local")     # different base URL → 2 more
    p2.search_forums("cacheforum", limit=4)
    assert len(calls) == 4


def _tavily_result_handler():
    def handler(method, url, body, headers):
        return _FakeResponse(200, {
            "results": [{"title": "T", "url": "https://icmag.com/t",
                         "content": "teaser", "score": 0.2}]
        })
    return handler


def test_tavily_search_domains_cache_key_varies(monkeypatch):
    calls = _patch_httpx(monkeypatch, _tavily_result_handler())
    p = TavilyProvider("k")

    p.search_domains("dm", ["icmag.com"], limit=3, include_raw_content=True)
    p.search_domains("dm", ["icmag.com"], limit=3, include_raw_content=True)
    assert len(calls) == 1  # identical config → cache hit

    p.search_domains("dm", ["icmag.com"], limit=3, include_raw_content=False)
    assert len(calls) == 2  # include_raw_content folded into key

    p.search_domains("dm", ["overgrow.com"], limit=3, include_raw_content=True)
    assert len(calls) == 3  # different domain set

    p.search_domains("dm", ["overgrow.com", "icmag.com"], limit=3, include_raw_content=True)
    assert len(calls) == 4

    # Same domain SET, different order → same deterministic key → cache hit.
    p.search_domains("dm", ["icmag.com", "overgrow.com"], limit=3, include_raw_content=True)
    assert len(calls) == 4


def test_searxng_normalized_base_url_strips_credentials():
    p = SearXNGProvider("http://user:pw@searx.local:8888/some/path/?q=1#frag")
    assert p._normalized_base_url() == "http://searx.local:8888/some/path"
    # Unschemed/local values still produce a stable key.
    p2 = SearXNGProvider("searx.local")
    assert p2._normalized_base_url() == "searx.local"


# ===========================================================================
# Codex re-verification round 2 — child anchoring + negation, subject vouching
# ===========================================================================

# --- Blocker 1: child must be anchored; negated parentage dropped ----------

def test_negated_parentage_evidence_is_dropped():
    phrase = "Subject is not a cross of Alpha and Beta"
    out = _parse_response(
        _row_json(["Alpha", "Beta"], evidence=phrase),
        "Subject",
        _results(f"{phrase}, according to the source."),
    )
    assert out.lineage == []


def test_unanchored_child_is_dropped():
    # The cited source never mentions the claimed child.
    out = _parse_response(
        _row_json(["Alpha", "Beta"], evidence="Alpha x Beta", child="Mystery Strain"),
        "Subject",
        _results("Subject is Alpha × Beta, a cannabis hybrid."),
    )
    assert out.lineage == []


def test_genuine_cross_passes_child_and_parent_anchoring():
    phrase = "Blue Dream is a cross of Blueberry and Haze"
    out = _parse_response(
        _row_json(["Blueberry", "Haze"], evidence=phrase, child="Blue Dream"),
        "Blue Dream",
        _results(f"{phrase}, a sativa-dominant hybrid."),
    )
    assert len(out.lineage) == 1
    assert out.lineage[0]["child"] == "Blue Dream"
    assert out.lineage[0]["parents"] == ["Blueberry", "Haze"]


def test_other_negation_cues_dropped():
    for phrase in (
        "Blue Dream is unrelated to Blueberry and Haze",
        "Blue Dream has no relation to Blueberry and Haze",
        "The cross is falsely claimed by Blue Dream fans, not Blueberry",
    ):
        out = _parse_response(
            _row_json(["Blueberry", "Haze"], evidence=phrase, child="Blue Dream"),
            "Blue Dream",
            _results(f"Blue Dream: {phrase}."),
        )
        assert out.lineage == [], phrase


# --- Blocker 2: subject vouching requires a source that mentions it --------

def test_no_claim_unrelated_real_url_does_not_materialize_subject():
    """No claim targets the subject; the only real URL is about a different
    cultivar and never mentions Subject → subject must not be minted."""
    _merge(
        "mixed-vouch",
        "subject",
        [
            {"title": "Answer", "url": "tavily://answer/Subject",
             "engine": "tavily-answer"},
            {"title": "Other Cultivar", "url": "https://leafly.com/other",
             "engine": "leafly"},
        ],
        [],
    )
    assert kb.get_strain("subject") is None


def test_no_claim_real_url_mentioning_subject_materializes_subject():
    _merge(
        "real-vouch",
        "mentionedsubject",
        [{"title": "Mentioned Subject Review",
          "url": "https://leafly.com/mentionedsubject", "engine": "leafly"}],
        [],
    )
    assert kb.get_strain("mentionedsubject") is not None


# --- Blocker 3: source-side negation the LLM's quote omitted ---------------

def test_negation_omitted_from_evidence_is_still_dropped():
    """Codex live repro: the source negates the cross, the LLM's quote
    silently dropped the 'not'."""
    out = _parse_response(
        _row_json(["Alpha", "Beta"], evidence="Subject is a cross of Alpha and Beta"),
        "Subject",
        _results("Subject is not a cross of Alpha and Beta."),
    )
    assert out.lineage == []


def test_prefix_negation_omitted_from_exact_substring_is_dropped():
    """Codex live repro #2: exact substring quote must still check its
    surrounding sentence for negation ('It is false that ...')."""
    out = _parse_response(
        _row_json(["Alpha", "Beta"], evidence="Subject is a cross of Alpha and Beta"),
        "Subject",
        _results("It is false that Subject is a cross of Alpha and Beta."),
    )
    assert out.lineage == []


def test_genuine_claim_survives_unrelated_negation_sentence():
    """A 'not' in a sentence that does not describe this cross must not
    poison a genuine, well-grounded claim."""
    out = _parse_response(
        _row_json(
            ["Blueberry", "Haze"],
            evidence="Blue Dream is a cross of Blueberry and Haze",
            child="Blue Dream",
        ),
        "Blue Dream",
        _results(
            "Blue Dream is a cross of Blueberry and Haze. "
            "Its exact breeder is not universally agreed."
        ),
    )
    assert len(out.lineage) == 1
    assert out.lineage[0]["parents"] == ["Blueberry", "Haze"]


def test_negation_word_omitted_from_overlap_evidence_is_dropped():
    """The token-overlap fallback must also refuse a source sentence whose
    generic negation word the quote omitted."""
    assert llm_extractor._evidence_grounded(
        "Subject is a cross of Alpha and Beta",
        "Subject is not a cross of Alpha and Beta.",
    ) is False
    # But a genuine quote in a multi-sentence source still grounds.
    assert llm_extractor._evidence_grounded(
        "Blue Dream is a cross of Blueberry and Haze",
        "Blue Dream is a cross of Blueberry and Haze. "
        "Its exact breeder is not universally agreed.",
    ) is True
