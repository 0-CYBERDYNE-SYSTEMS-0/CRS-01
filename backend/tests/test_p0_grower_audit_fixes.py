"""Regression tests for P0 findings from the craft grower & breeder field audit."""
from __future__ import annotations

import json

from src.ingestion.research import providers as providers_mod
from src.ingestion.research.extractor import extract_lineage
from src.ingestion.research.orchestrator import ResearchOrchestrator
from src.ingestion.research.providers import ProviderResult, SearXNGProvider


class TestExtractorP0Fixes:
    def test_runtz_leafly_no_re_i_lowercase_bleed(self):
        claims = extract_lineage(
            "Runtz",
            {
                "title": "Runtz Weed Strain Information",
                "url": "https://www.leafly.com/strains/runtz",
                "snippet": "Runtz is made by Cookies Fam by crossing Zkittlez with Gelato and it is loved for its fruity flavor profile.",
                "source": "searxng",
            },
        )
        assert any(
            {c.parent_a, c.parent_b} == {"Zkittlez", "Gelato"} for c in claims
        ), f"got {[(c.parent_a, c.parent_b) for c in claims]}"

    def test_runtz_natural_breeder_phrasings(self):
        cases = [
            (
                "https://www.cannaconnection.com/strains/runtz",
                "Runtz comes from two popular strains - Zkittlez and Gelato, delivering candy aromatics.",
            ),
            (
                "https://en.seedfinder.eu/strain-info/Runtz/Cookies/",
                "Runtz genetics created by combining genetics from Zkittlez and Gelato.",
            ),
            (
                "https://treehousecannabis.com/strains/runtz",
                "Runtz genetics come from a two-parent cross: Zkittlez on one side and Gelato, usually Gelato #33, on the other.",
            ),
        ]
        for url, snippet in cases:
            claims = extract_lineage(
                "Runtz",
                {"title": "Runtz", "url": url, "snippet": snippet, "source": "searxng"},
            )
            assert any(
                {c.parent_a, c.parent_b} == {"Zkittlez", "Gelato"} for c in claims
            ), f"failed on {url}: {[(c.parent_a, c.parent_b) for c in claims]}"

    def test_cinderella_99_negation_dropped(self):
        claims = extract_lineage(
            "Cinderella 99",
            {
                "title": "Cinderella 99 Genetics",
                "url": "https://cannoptikum.com/cinderella-99",
                "snippet": "The strain is not simply Jack Herer × Shiva Skunk. That shortened formula removes Princess.",
                "source": "searxng",
            },
        )
        assert claims == []

    def test_cinderella_99_reverse_cross_dropped(self):
        claims = extract_lineage(
            "Cinderella 99",
            {
                "title": "Haze × Cinderella 99",
                "url": "https://example.test/haze-c99",
                "snippet": "Super C99 is a hybrid of Haze × Cinderella 99.",
                "source": "searxng",
            },
        )
        assert claims == []

    def test_northern_lights_reverse_cross_dropped(self):
        claims = extract_lineage(
            "Northern Lights",
            {
                "title": "Northern Light x Lavender",
                "url": "https://example.test/nl-lav",
                "snippet": "Caramelo is a cross of Northern Light × Lavender.",
                "source": "searxng",
            },
        )
        assert claims == []

    def test_excerpt_snaps_to_word_boundaries(self):
        text = (
            "Discovered in California, GMO Cookies was created by crossing "
            "Chemdawg and Girl Scout Cookies in 2013 for heavy resin production."
        )
        claims = extract_lineage(
            "GMO",
            {"title": "GMO", "url": "https://example.test/gmo", "snippet": text, "source": "searxng"},
        )
        assert claims
        excerpt = claims[0].snippet_excerpt
        assert not excerpt.startswith("hemdawg")
        assert "Chemdawg" in excerpt and "Girl Scout Cookies" in excerpt


class TestProviderAndOrchestratorP0Fixes:
    def test_searxng_rejects_empty_host_proxy_urls(self, monkeypatch):
        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {
                    "results": [
                        {"title": "Bad proxy", "url": "http:///go/v1/AVkqgw123", "content": "Runtz is Zkittlez x Gelato"},
                        {"title": "Good", "url": "https://leafly.com/strains/runtz", "content": "Runtz is Zkittlez x Gelato"},
                    ]
                }

        class _Client:
            def __init__(self, **kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def get(self, url, params=None):
                return _Resp()

        monkeypatch.setattr(providers_mod.httpx, "Client", _Client)
        out = SearXNGProvider("http://searx.local").search("Runtz cannabis", limit=5)
        assert [r.url for r in out] == ["https://leafly.com/strains/runtz"]

    def test_off_topic_wiki_filtered_and_completed_at_recorded(self, tmp_path):
        class _FakeProvider:
            name = "searxng"
            def search(self, query, limit=8):
                return [
                    ProviderResult(
                        title="Runt - Wikipedia",
                        url="https://en.wikipedia.org/wiki/Runt",
                        snippet="A runt is an animal that is unusually small in its litter.",
                        source="wikipedia",
                    ),
                    ProviderResult(
                        title="Runtz cannabis strain",
                        url="https://leafly.com/strains/runtz",
                        snippet="Runtz is a cannabis strain made by crossing Zkittlez with Gelato.",
                        source="searxng",
                    ),
                ]

        ledger = tmp_path / "ledger.jsonl"
        run = ResearchOrchestrator(
            providers=[_FakeProvider()], max_depth=0, ledger_path=ledger
        ).run("Runtz")
        assert run.completed_at > 0
        urls = [s["url"] for s in run.sources_visited]
        assert "https://en.wikipedia.org/wiki/Runt" not in urls
        assert "https://leafly.com/strains/runtz" in urls
        assert any({c.parent_a, c.parent_b} == {"Zkittlez", "Gelato"} for c in run.lineage_claims)
        first_row = json.loads(ledger.read_text().splitlines()[0])
        assert first_row["completed_at"] > 0
