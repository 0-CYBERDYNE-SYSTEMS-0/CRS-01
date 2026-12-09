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


class TestKbSearchAliasesAndEvidenceP0Fixes:
    def test_search_normalizes_hyphens_spaces_and_aliases(self, client):
        from src.graph import kb

        with kb.connect() as conn:
            kb.upsert_strain(conn, "Cinderella 99")
            kb.upsert_strain(conn, "Chemdog 91")
            kb.upsert_strain(conn, "GMO")
            kb.upsert_strain(conn, "Chem D")
            kb.upsert_strain(conn, "Triangle Kush")
        # Safe aliases seed on next connect()
        for query, expected_slug in [
            ("C99", "cinderella-99"),
            ("c-99", "cinderella-99"),
            ("Chem 91", "chemdog-91"),
            ("Chem D", "chem-d"),
            ("chemdog d", "chem-d"),
            ("Garlic Cookies", "gmo"),
            ("TriangleKush", "triangle-kush"),
        ]:
            matches = client.get(f"/api/v1/graph/strains/search?q={query}").json()["matches"]
            assert any(m["slug"] == expected_slug for m in matches), (
                f"query {query!r} missed {expected_slug!r}: {matches}"
            )

    def test_white_widow_brazil_sativa_alias_reaches_consensus(self):
        from src.graph import kb

        with kb.connect() as conn:
            kb.upsert_strain(conn, "Brazilian Sativa")
            kb.upsert_strain(conn, "South Indian Indica")
        kb.merge_research_run({
            "query": "White Widow",
            "run_id": "ww-p0-1",
            "started_at": 1724000000,
            "completed_at": 1724000001,
            "providers_used": ["t"],
            "sources_visited": [],
            "lineage_claims": [
                {
                    "child": "White Widow",
                    "parent_a": "Brazil Sativa",
                    "parent_b": "South Indian Indica",
                    "source_url": "https://allbud.com/strains/white-widow",
                    "source_title": "AllBud",
                    "source_engine": "t",
                    "snippet_excerpt": "Brazil Sativa X South Indian Indica",
                    "confidence": 0.75,
                },
                {
                    "child": "White Widow",
                    "parent_a": "Brazilian Sativa",
                    "parent_b": "South Indian Indica",
                    "source_url": "https://en.wikipedia.org/wiki/White_Widow_(cannabis)",
                    "source_title": "Wikipedia",
                    "source_engine": "t",
                    "snippet_excerpt": "Brazilian Sativa × South Indian Indica",
                    "confidence": 0.8,
                },
            ],
            "strain_meta": {},
        })
        ww = kb.get_strain("white-widow")
        assert ww["data"]["trust_tier"] == "COMMUNITY_CONSENSUS"
        assert kb.strain_conflicts("white-widow") == []

    def test_neighborhood_domain_and_source_counts_never_contradict(self, client):
        from src.graph import kb

        with kb.connect() as conn:
            kb.upsert_strain(conn, "Zkittlez")
            kb.upsert_strain(conn, "Gelato")
        kb.merge_research_run({
            "query": "Runtz",
            "run_id": "runtz-counts",
            "started_at": 1724000000,
            "completed_at": 1724000001,
            "providers_used": ["t"],
            "sources_visited": [],
            "lineage_claims": [
                {
                    "child": "Runtz",
                    "parent_a": "Zkittlez",
                    "parent_b": "Gelato",
                    "source_url": "https://leafly.com/strains/runtz",
                    "source_title": "Leafly",
                    "source_engine": "t",
                    "snippet_excerpt": "Zkittlez x Gelato",
                    "confidence": 0.8,
                },
                {
                    "child": "Runtz",
                    "parent_a": "Zkittlez",
                    "parent_b": "Gelato",
                    "source_url": "https://seedfinder.eu/en/strain-info/Runtz/Cookies/",
                    "source_title": "SeedFinder",
                    "source_engine": "t",
                    "snippet_excerpt": "Zkittlez x Gelato",
                    "confidence": 0.8,
                },
            ],
            "strain_meta": {},
        })
        hood = client.get("/api/v1/graph/strains/runtz/neighborhood?depth=1").json()
        st = hood["stats"]
        assert st["independent_domains"] <= st["sources_consulted"]
        assert st["subject_independent_domains"] <= st["subject_sources_count"]
        assert st["subject_independent_domains"] == 2
        claim_nodes = [n for n in hood["nodes"] if n["type"] == "Claim"]
        assert all(n["data"].get("child_slug") == "runtz" for n in claim_nodes)

    def test_evidence_include_quarantined_and_restore_roundtrip(self, client):
        from src.graph import kb

        with kb.connect() as conn:
            kb.upsert_strain(conn, "Brazilian Sativa")
            kb.upsert_strain(conn, "South Indian Indica")
        kb.merge_research_run({
            "query": "White Widow",
            "run_id": "ww-q-rt",
            "started_at": 1724000000,
            "completed_at": 1724000001,
            "providers_used": ["t"],
            "sources_visited": [],
            "lineage_claims": [
                {
                    "child": "White Widow",
                    "parent_a": "Brazil Sativa",
                    "parent_b": "South Indian Indica",
                    "source_url": "https://allbud.com/strains/white-widow",
                    "source_title": "AllBud",
                    "source_engine": "t",
                    "snippet_excerpt": "Brazil Sativa X South Indian Indica",
                    "confidence": 0.75,
                },
            ],
            "strain_meta": {},
        })
        # Quarantine using canonical parent slug even though raw row recorded alias slug
        q_resp = client.post(
            "/api/v1/graph/observations/quarantine",
            json={
                "child_slug": "white-widow",
                "parent_slug": "brazilian-sativa",
                "source_url": "https://allbud.com/strains/white-widow",
                "quarantined": True,
            },
        )
        assert q_resp.status_code == 200, q_resp.text
        ev = client.get(
            "/api/v1/graph/strains/white-widow/evidence?include_quarantined=true"
        ).json()
        assert len(ev["quarantined_observations"]) == 1
        assert ev["quarantined_observations"][0]["parent"] == "brazilian-sativa"

        # Restore works cleanly too
        r_resp = client.post(
            "/api/v1/graph/observations/quarantine",
            json={
                "child_slug": "white-widow",
                "parent_slug": "brazilian-sativa",
                "source_url": "https://allbud.com/strains/white-widow",
                "quarantined": False,
            },
        )
        assert r_resp.status_code == 200, r_resp.text
        ev_after = client.get(
            "/api/v1/graph/strains/white-widow/evidence?include_quarantined=true"
        ).json()
        assert ev_after["quarantined_observations"] == []

    def test_zero_edge_strain_reports_zero_confidence_after_recompute(self):
        from src.graph import kb

        with kb.connect() as conn:
            kb.upsert_strain(conn, "Empty Cut")
            kb.recompute(conn)
        node = kb.get_strain("empty-cut")
        assert node["data"]["confidence"] == 0.0
        assert node["data"]["trust_tier"] == "ANECDOTAL"


class TestBreederCorpusAuditP05Fixes:
    """Regression suite grounded in the parallel Breeder Corpus Audit (t5x)."""

    def test_three_way_uppercase_x_cross_preserves_all_three_parents(self):
        claims = extract_lineage(
            "Super Silver Haze",
            {
                "title": "Super Silver Haze",
                "url": "https://example.test/ssh",
                "snippet": "Super Silver Haze is created through crossing Skunk #1 X Northern Lights #5 X Haze strains.",
                "source": "searxng",
            },
        )
        assert claims
        parents = {claims[0].parent_a, claims[0].parent_b, *claims[0].extra_parents}
        assert parents == {"Skunk #1", "Northern Lights #5", "Haze"}

    def test_three_way_comma_oxford_and_retains_extra_parent(self):
        claims = extract_lineage(
            "Jack Herer",
            {
                "title": "Jack Herer",
                "url": "https://example.test/jh",
                "snippet": "Lineage: Haze, Northern Lights #5, and Shiva Skunk",
                "source": "searxng",
            },
        )
        assert claims
        parents = {claims[0].parent_a, claims[0].parent_b, *claims[0].extra_parents}
        assert parents == {"Haze", "Northern Lights #5", "Shiva Skunk"}

    def test_slash_name_and_trailing_male_role(self):
        claims = extract_lineage(
            "Oregon Lemons",
            {
                "title": "Oregon Lemons",
                "url": "https://example.test/ol",
                "snippet": "Oregon Lemons is Lemon Diesel cutting crossed with the Face/Off OG Bx1 Male.",
                "source": "searxng",
            },
        )
        assert claims
        c = claims[0]
        assert {c.parent_a, c.parent_b} == {"Lemon Diesel", "Face/Off OG Bx1"}
        assert c.parent_roles.get("Face/Off OG Bx1") == "male"

    def test_lowercase_articles_do_not_break_prose_triggers(self):
        c1 = extract_lineage(
            "Girl Scout Cookies",
            {
                "title": "GSC",
                "url": "https://example.test/gsc",
                "snippet": "GSC is Durban Poison crossed with an OG Kush.",
                "source": "searxng",
            },
        )
        assert any({c.parent_a, c.parent_b} == {"Durban Poison", "OG Kush"} for c in c1)

        c2 = extract_lineage(
            "Triangle Kush",
            {
                "title": "Triangle Kush",
                "url": "https://example.test/tk",
                "snippet": "An Indica-dominant cross of Emerald Triangle and the Hindu Kush.",
                "source": "searxng",
            },
        )
        assert any({c.parent_a, c.parent_b} == {"Emerald Triangle", "Hindu Kush"} for c in c2)

    def test_unicode_whitespace_curly_quotes_and_html_entities(self):
        c1 = extract_lineage(
            "Black Cherry Punch",
            {
                "title": "Black Cherry Punch",
                "url": "https://example.test/bcp",
                "snippet": "Black Cherry Punch is a cross of Purple Punch × Black\u202fCherry\u202fPie.",
                "source": "searxng",
            },
        )
        assert any({c.parent_a, c.parent_b} == {"Purple Punch", "Black Cherry Pie"} for c in c1)

        c2 = extract_lineage(
            "Bubble Chem",
            {
                "title": "Bubble Chem",
                "url": "https://example.test/bc",
                "snippet": "Bubble Chem (Chemdog’s Sister x Sag's Bubbleberry)",
                "source": "searxng",
            },
        )
        assert any({c.parent_a, c.parent_b} == {"Chemdog's Sister", "Sag's Bubbleberry"} for c in c2)

        c3 = extract_lineage(
            "Ghost Train",
            {
                "title": "Ghost Train",
                "url": "https://example.test/gt",
                "snippet": "Neville&#x27;s Haze × Ghost OG",
                "source": "searxng",
            },
        )
        assert any({c.parent_a, c.parent_b} == {"Neville's Haze", "Ghost OG"} for c in c3)

    def test_contrast_clause_drops_negated_and_keeps_true_dotted_parent(self):
        claims = extract_lineage(
            "Cinderella 99",
            {
                "title": "Cinderella 99",
                "url": "https://example.test/c99",
                "snippet": "Often mistakenly listed as Jack Herer × Shiva Skunk; Cinderella 99 is actually Princess (female) × P.94 (male).",
                "source": "searxng",
            },
        )
        assert claims
        assert not any(
            "Jack Herer" in (c.parent_a, c.parent_b) for c in claims
        )
        hit = next(
            (c for c in claims if {c.parent_a, c.parent_b} == {"Princess", "P.94"}),
            None,
        )
        assert hit is not None
        assert hit.parent_roles == {"Princess": "female", "P.94": "male"}

    def test_leading_apostrophe_and_digit_cut_names(self):
        c1 = extract_lineage(
            "Sour Diesel",
            {
                "title": "Sour Diesel",
                "url": "https://example.test/sd",
                "snippet": "Sour Diesel = '91 Chemdog x Mass Super Skunk",
                "source": "searxng",
            },
        )
        assert any({c.parent_a, c.parent_b} == {"'91 Chemdog", "Mass Super Skunk"} for c in c1)

        c2 = extract_lineage(
            "Blueberry Headband",
            {
                "title": "Blueberry Headband",
                "url": "https://example.test/bh",
                "snippet": "Blueberry Headband is a cross of 707 Headband and Blueberry.",
                "source": "searxng",
            },
        )
        assert any({c.parent_a, c.parent_b} == {"707 Headband", "Blueberry"} for c in c2)

    def test_empty_host_http_returns_none_in_agreement_and_searxng_fills_limit(self, monkeypatch):
        from src.graph.agreement import independent_domains, registrable_domain

        assert registrable_domain("http:///go/v1/AVkqgw123") is None
        assert independent_domains(["http:///go/v1/a", "http:///go/v1/b"]) == set()

        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return {
                    "results": [
                        {"title": "Bad1", "url": "http:///go/v1/a", "content": "x"},
                        {"title": "Bad2", "url": "http:///go/v1/b", "content": "x"},
                        {"title": "Good1", "url": "https://leafly.com/strains/runtz", "content": "x"},
                        {"title": "Good2", "url": "https://seedfinder.eu/en/strain-info/Runtz/Cookies/", "content": "x"},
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
        out = SearXNGProvider("http://searx.local").search("Runtz", limit=2)
        assert len(out) == 2
        assert [r.url for r in out] == [
            "https://leafly.com/strains/runtz",
            "https://seedfinder.eu/en/strain-info/Runtz/Cookies/",
        ]

    def test_recompute_never_materializes_self_loop(self):
        from src.graph import kb

        with kb.connect() as conn:
            kb.upsert_strain(conn, "Chemdawg")
            kb.record_lineage_observation(
                conn, "Chemdawg", "Chemdawg", "https://example.test/loop", confidence=0.8
            )
            kb.recompute(conn)
            edges = conn.execute(
                "SELECT * FROM lineage_edges WHERE child_slug='chemdawg' AND parent_slug='chemdawg'"
            ).fetchall()
        assert edges == []

    def test_llm_extractor_dot_slash_anchoring_and_semicolon_contrast(self):
        from src.ingestion.research.llm_extractor import _evidence_grounded, _name_anchored

        assert _name_anchored("P94", "Original formula: Princess x P.94")
        assert _name_anchored("Face Off OG", "Lemon Diesel x Face/Off OG BX1")
        assert _evidence_grounded(
            "it is Princess x P.94",
            "Cinderella 99 is not simply Jack Herer x Shiva Skunk; it is Princess x P.94.",
        )

    def test_spaced_cut_query_chem_d_does_not_fuzzy_match_chemdawg_or_chem91(self, client):
        from src.graph import kb

        with kb.connect() as conn:
            kb.upsert_strain(conn, "Chemdawg")
            kb.upsert_strain(conn, "Chemdog 91")
        matches = client.get("/api/v1/graph/strains/search?q=Chem%20D").json()["matches"]
        assert matches == [], f"Chem D must not falsely match sibling cuts: {matches}"

    def test_recompute_updates_lineage_claim_trust_tier_to_consensus(self, client):
        from src.graph import kb

        with kb.connect() as conn:
            kb.upsert_strain(conn, "Brazilian Sativa")
            kb.upsert_strain(conn, "South Indian Indica")
        kb.merge_research_run({
            "query": "White Widow",
            "run_id": "ww-claim-tier",
            "started_at": 1724000000,
            "completed_at": 1724000001,
            "providers_used": ["t"],
            "sources_visited": [],
            "lineage_claims": [
                {
                    "child": "White Widow",
                    "parent_a": "Brazilian Sativa",
                    "parent_b": "South Indian Indica",
                    "source_url": "https://allbud.com/strains/white-widow",
                    "source_title": "AllBud",
                    "source_engine": "t",
                    "snippet_excerpt": "Brazilian Sativa × South Indian Indica",
                    "confidence": 0.75,
                },
                {
                    "child": "White Widow",
                    "parent_a": "Brazilian Sativa",
                    "parent_b": "South Indian Indica",
                    "source_url": "https://en.wikipedia.org/wiki/White_Widow_(cannabis)",
                    "source_title": "Wikipedia",
                    "source_engine": "t",
                    "snippet_excerpt": "Brazilian Sativa × South Indian Indica",
                    "confidence": 0.8,
                },
            ],
            "strain_meta": {},
        })
        hood = client.get("/api/v1/graph/strains/white-widow/neighborhood?depth=1").json()
        claim_tiers = [n["data"]["trust_tier"] for n in hood["nodes"] if n["type"] == "Claim"]
        assert claim_tiers and all(t == "COMMUNITY_CONSENSUS" for t in claim_tiers)

    def test_wikipedia_veterinary_runt_with_breeding_word_is_filtered_out(self):
        kept = ResearchOrchestrator._filter_cannabis_results(
            [
                ProviderResult(
                    title="Runt",
                    url="https://en.wikipedia.org/wiki/Runt",
                    snippet="A runt is a small animal in a litter; selective breeding affects size.",
                    source="wikipedia",
                ),
            ],
            is_subject=True,
        )
        assert kept == []
