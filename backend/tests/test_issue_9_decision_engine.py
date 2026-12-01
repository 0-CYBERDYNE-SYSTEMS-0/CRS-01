"""Issue #9 — pluggable System One decision engine (offline).

The locked invariant under test everywhere here: System One output is
ADVISORY. It shades and orders the UI, it never gates a KB write, and it
never changes a trust tier (VERIFIED stays human-only; consensus still
comes from 2+ independent registrable domains of raw evidence).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.graph import kb
from src.ingestion.research import decision_engine as de
from src.ingestion.research.extractor import LineageClaim


# ---------------------------------------------------------------------------
# Fakes / helpers
# ---------------------------------------------------------------------------

class FakeAdapter(de.DecisionAdapter):
    """Returns canned JSON per call; never touches the network."""

    def __init__(self, replies):
        super().__init__(
            name="fake",
            base_url="https://fake.test/v1",
            api_key="fake",
            model="fake/decision-1",
        )
        self.replies = replies
        self.calls = 0

    def complete(self, *, system, user, schema=None):
        self.calls += 1
        reply = self.replies[self.calls - 1] if self.calls - 1 < len(self.replies) else None
        if isinstance(reply, Exception):
            raise reply
        return reply


def _use_adapter(monkeypatch, adapter):
    monkeypatch.setattr(de, "resolve_adapter", lambda: adapter)


def _claim(child, parents, url, confidence=0.7, excerpt=""):
    return {
        "child": child,
        "parent_a": parents[0] if parents else "",
        "parent_b": parents[1] if len(parents) > 1 else "",
        "extra_parents": list(parents[2:]),
        "source_url": url,
        "source_title": f"{child} lineage",
        "source_engine": "test",
        "snippet_excerpt": excerpt,
        "confidence": confidence,
    }


def _source(url, title="", snippet="", kind="forum_thread"):
    return {
        "url": url,
        "title": title,
        "snippet": snippet,
        "source_kind": kind,
        "engine": "test",
    }


# ---------------------------------------------------------------------------
# 0. Default off — the deterministic path needs no configuration
# ---------------------------------------------------------------------------

def test_engine_is_off_without_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("CRS_DECISION_ENABLED", raising=False)
    assert de.decision_enabled() is False
    assert de.resolve_adapter() is None


def test_functions_are_total_when_disabled():
    verdicts = de.triage_sources(
        [_source("https://a.com/x", "Blue Dream", "cannabis strain parents")],
        subject="Blue Dream",
    )
    assert verdicts and verdicts[0]["decision_model"] == de.DETERMINISTIC_MODEL

    evals = de.evaluate_claims(
        [_claim("Blue Dream", ["Haze", "Blueberry"], "https://a.com/x")]
    )
    assert evals[0]["signal_grade"] in de.SIGNAL_GRADES
    assert evals[0]["decision_model"] == de.DETERMINISTIC_MODEL

    assert de.detect_echo_urls([]) == []
    assert de.classify_conflict(
        {"parents": ["a"], "sources": []}, {"parents": ["b"], "sources": []}
    )["decision_model"] == de.DETERMINISTIC_MODEL
    assert de.suggest_pending_parent("", candidates=[]) is None
    assert de.should_recurse_parent("Haze") is True


# ---------------------------------------------------------------------------
# 1. Source triage
# ---------------------------------------------------------------------------

def test_triage_drops_empty_duplicate_and_off_topic_sources():
    rows = de.triage_sources(
        [
            {"url": "", "title": "x", "snippet": "x"},
            _source("https://a.com/x", "Blue Dream", "cannabis strain lineage"),
            _source("https://a.com/x", "Blue Dream", "cannabis strain lineage"),
            _source("https://b.com/y", "", ""),
            _source("https://c.com/z", "Citrus fruit salad", "a recipe for pomelo and orange"),
        ],
        subject="Blue Dream",
    )
    reasons = {r["url"]: r["reason"] for r in rows}
    assert reasons[""] == "no_url"
    assert reasons["https://b.com/y"] == "no_text"
    assert reasons["https://c.com/z"] == "off_topic"
    # Duplicate is the second occurrence of a.com/x.
    assert [r["reason"] for r in rows if r["url"] == "https://a.com/x"] == [
        "informative",
        "duplicate",
    ]
    assert [r["keep"] for r in rows] == [False, True, False, False, False]


def test_triage_allows_a_model_that_wants_to_drop_everything(monkeypatch):
    """An honest empty set is the pipeline's call, not System One's: an
    all-drop reply is ignored and the deterministic triage stands."""
    adapter = FakeAdapter(
        [json.dumps({"sources": [
            {"index": 0, "keep": False, "reason": "junk"},
            {"index": 1, "keep": False, "reason": "junk"},
        ]})]
    )
    _use_adapter(monkeypatch, adapter)
    rows = de.triage_sources(
        [
            _source("https://a.com/x", "Blue Dream", "cannabis strain"),
            _source("https://b.com/y", "Blue Dream", "cannabis strain"),
        ],
        subject="Blue Dream",
    )
    assert all(r["keep"] for r in rows)
    assert all(r["decision_model"] == de.DETERMINISTIC_MODEL for r in rows)


# ---------------------------------------------------------------------------
# 2. Claim evaluation
# ---------------------------------------------------------------------------

def test_evaluate_rewards_independent_corroboration_and_mutates_claims():
    claims = [
        _claim("Blue Dream", ["Haze", "Blueberry"], "https://a.com/x"),
        _claim("Blue Dream", ["Haze", "Blueberry"], "https://b.com/y"),
    ]
    out = de.evaluate_claims(claims)
    assert {c["signal_grade"] for c in out} == {"A"}
    # In-place annotation on dicts.
    assert claims[0]["signal_grade"] == "A"
    assert claims[0]["signal_score"] == out[0]["signal_score"]


def test_evaluate_marks_negated_evidence_noise():
    claims = [
        _claim(
            "Blue Dream",
            ["Haze", "Blueberry"],
            "https://a.com/x",
            excerpt=(
                "Blue Dream is not a cross of Haze and Blueberry; that rumor "
                "is false and has been debunked."
            ),
        )
    ]
    out = de.evaluate_claims(claims)
    assert out[0]["relation_class"] == "negated"
    assert out[0]["signal_grade"] == "NOISE"
    assert out[0]["signal_score"] == 0.0


def test_evaluate_discounts_echoed_copy():
    claims = [
        _claim("Blue Dream", ["Haze", "Blueberry"], "https://a.com/x"),
        _claim("Blue Dream", ["Haze", "Blueberry"], "https://b.com/y"),
    ]
    plain = de.evaluate_claims(claims)
    echoed = de.evaluate_claims(claims, echo_urls={"https://b.com/y"})
    by_index_echo = {r["index"]: r for r in echoed}
    assert by_index_echo[1]["echo_flag"] is True
    assert by_index_echo[1]["signal_score"] < plain[1]["signal_score"]


def test_evaluate_annotates_lineage_claim_objects():
    claim = LineageClaim(
        child="Runtz",
        parent_a="Cookies",
        parent_b="OG",
        source_url="https://a.com/runtz",
        source_title="Runtz",
        source_engine="test",
    )
    de.evaluate_claims([claim])
    assert claim.signal_grade in de.SIGNAL_GRADES
    assert claim.decision_model == de.DETERMINISTIC_MODEL
    payload = claim.to_dict()
    assert payload["signal_grade"] == claim.signal_grade
    assert payload["relation_class"] == claim.relation_class


def test_evaluate_discards_out_of_vocabulary_model_grades(monkeypatch):
    adapter = FakeAdapter(
        [json.dumps({"claims": [
            {"index": 0, "signal_grade": "S", "relation_class": "made_up"},
        ]})]
    )
    _use_adapter(monkeypatch, adapter)
    out = de.evaluate_claims(
        [_claim("Blue Dream", ["Haze", "Blueberry"], "https://a.com/x")]
    )
    assert out[0]["signal_grade"] in de.SIGNAL_GRADES
    assert out[0]["relation_class"] in de.RELATION_CLASSES
    assert out[0]["decision_model"] == de.DETERMINISTIC_MODEL  # rejected reply


def test_evaluate_applies_a_valid_model_reply(monkeypatch):
    adapter = FakeAdapter(
        [json.dumps({"claims": [
            {"index": 0, "signal_grade": "NOISE", "relation_class": "speculative"},
        ]})]
    )
    _use_adapter(monkeypatch, adapter)
    out = de.evaluate_claims(
        [_claim("Blue Dream", ["Haze", "Blueberry"], "https://a.com/x")]
    )
    assert out[0]["signal_grade"] == "NOISE"
    assert out[0]["relation_class"] == "speculative"
    assert out[0]["decision_model"] == "fake/decision-1"


def test_adapter_failure_fails_open_to_deterministic(monkeypatch):
    _use_adapter(monkeypatch, FakeAdapter([RuntimeError("boom")]))
    out = de.evaluate_claims(
        [_claim("Blue Dream", ["Haze", "Blueberry"], "https://a.com/x")]
    )
    assert out[0]["decision_model"] == de.DETERMINISTIC_MODEL


# ---------------------------------------------------------------------------
# 3. Echo detection
# ---------------------------------------------------------------------------

_ECHO_TEXT = (
    "Blue Dream is a cross of Haze and Blueberry first bred in california "
    "by a breeder who kept the exact recipe secret for many years"
)


def test_echo_clusters_cross_domain_near_duplicates():
    clusters = de.detect_echo_urls(
        [
            _source("https://a.com/x", "Blue Dream lineage", _ECHO_TEXT),
            _source("https://b.com/y", "Blue Dream lineage", _ECHO_TEXT),
        ]
    )
    assert len(clusters) == 1
    assert clusters[0]["representative"] == "https://a.com/x"
    assert clusters[0]["urls"] == ["https://a.com/x", "https://b.com/y"]
    assert de.echo_url_set(clusters) == {"https://b.com/y"}


def test_echo_ignores_same_domain_and_paraphrase():
    same_domain = de.detect_echo_urls(
        [
            _source("https://a.com/x", "Blue Dream lineage", _ECHO_TEXT),
            _source("https://a.com/y", "Blue Dream lineage", _ECHO_TEXT),
        ]
    )
    assert same_domain == []
    different = de.detect_echo_urls(
        [
            _source("https://a.com/x", "Blue Dream", _ECHO_TEXT),
            _source(
                "https://b.com/y",
                "Northern Lights",
                "Northern Lights is a pure indica landrace from afghanistan "
                "stabilized in holland and prized for resin production",
            ),
        ]
    )
    assert different == []


def test_echo_is_deterministic_without_a_model(monkeypatch):
    """No adapter configured → still clusters (pure shingle math)."""
    assert de.resolve_adapter() is None
    clusters = de.detect_echo_urls(
        [
            _source("https://a.com/x", "Blue Dream lineage", _ECHO_TEXT),
            _source("https://b.com/y", "Blue Dream lineage", _ECHO_TEXT),
        ]
    )
    assert len(clusters) == 1


# ---------------------------------------------------------------------------
# 4. Conflict classification
# ---------------------------------------------------------------------------

def _entry(parents, sources):
    return {"parents": parents, "sources": sources}


def test_conflict_source_error_when_one_side_is_entirely_echoed():
    a = _entry(["haze", "blueberry"], [{"url": "https://a.com/x", "observed_at": 10}])
    b = _entry(["chemdawg", "afghani"], [{"url": "https://b.com/y", "observed_at": 11}])
    out = de.classify_conflict(a, b, echo_urls={"https://b.com/y"})
    assert out["conflict_class"] == "source_error"


def test_conflict_temporal_supersession():
    a = _entry(["haze", "blueberry"], [{"url": "https://a.com/x", "observed_at": 1_000_000}])
    b = _entry(["chemdawg", "afghani"], [{"url": "https://b.com/y", "observed_at": 1_000_000 + 400 * 86400}])
    out = de.classify_conflict(a, b)
    assert out["conflict_class"] == "temporal_supersession"


def test_conflict_regional_variant_when_parentage_overlaps():
    a = _entry(["haze", "blueberry"], [{"url": "https://a.com/x", "observed_at": 10}])
    b = _entry(["haze", "blueberry", "afghani"], [{"url": "https://b.com/y", "observed_at": 11}])
    out = de.classify_conflict(a, b)
    assert out["conflict_class"] == "regional_variant"


def test_conflict_unresolved_genuine_for_disjoint_sets():
    a = _entry(["haze", "blueberry"], [{"url": "https://a.com/x", "observed_at": 10}])
    b = _entry(["chemdawg", "afghani"], [{"url": "https://b.com/y", "observed_at": 11}])
    out = de.classify_conflict(a, b)
    assert out["conflict_class"] == "unresolved_genuine"


# ---------------------------------------------------------------------------
# 5. Pending-parent suggestion (constrained to real KB slugs)
# ---------------------------------------------------------------------------

def test_suggest_pending_parent_matches_acronym_and_alias():
    candidates = [
        {"slug": "girl-scout-cookies", "name": "Girl Scout Cookies"},
        {"slug": "og-kush", "name": "OG Kush"},
    ]
    assert de.suggest_pending_parent("GSC", candidates=candidates)["slug"] == (
        "girl-scout-cookies"
    )
    assert de.suggest_pending_parent(
        "Girl Scout Cookie", candidates=candidates
    )["slug"] == "girl-scout-cookies"


def test_suggest_pending_parent_returns_none_when_nothing_is_close():
    candidates = [{"slug": "og-kush", "name": "OG Kush"}]
    assert de.suggest_pending_parent("Zkittlez", candidates=candidates) is None


def test_suggest_pending_parent_never_escapes_the_candidate_set(monkeypatch):
    adapter = FakeAdapter(
        [json.dumps({"slug": "not-a-real-strain", "score": 1.0})]
    )
    _use_adapter(monkeypatch, adapter)
    out = de.suggest_pending_parent(
        "Girl Scout Cookies",
        candidates=[{"slug": "girl-scout-cookies", "name": "Girl Scout Cookies"}],
    )
    assert out["slug"] == "girl-scout-cookies"


# ---------------------------------------------------------------------------
# 6. Recursion gate
# ---------------------------------------------------------------------------

def test_recursion_gate_rejects_junk_self_and_visited():
    assert de.should_recurse_parent("") is False
    assert de.should_recurse_parent("unknown") is False
    assert de.should_recurse_parent("cross") is False
    assert de.should_recurse_parent(
        "Blue Dream", context={"subject": "Blue Dream", "visited": []}
    ) is False
    assert de.should_recurse_parent(
        "Haze", context={"subject": "Blue Dream", "visited": ["Haze"]}
    ) is False
    assert de.should_recurse_parent("Haze", context={"subject": "Blue Dream"}) is True


def test_recursion_ordering_never_vetoes_a_real_parent(monkeypatch):
    """A model reply must never remove a parent from the recursion queue —
    skipping a real parent would stop it being researched and materialized,
    silently changing edges and tiers. System One only reorders."""
    _use_adapter(monkeypatch, FakeAdapter([json.dumps({"recurse": False})]))
    claims = [
        _claim("Blue Dream", ["Haze", "Blueberry"], "https://a.com/x"),
        _claim("Blue Dream", ["Haze", "Chemdawg"], "https://b.com/y"),
    ]
    ordered = de.prioritize_parents(
        ["Blueberry", "Haze", "Chemdawg"], claims=claims
    )
    # Every input survives; Haze (2 independent domains) sorts first.
    assert sorted(ordered) == ["Blueberry", "Chemdawg", "Haze"]
    assert ordered[0] == "Haze"
    # The model veto is unreachable: should_recurse_parent is deterministic.
    assert de.should_recurse_parent("Haze") is True


def test_parent_priority_prefers_stored_signal_then_corroboration():
    graded = [
        {**_claim("Ghost", ["Haze", "Blueberry"], "https://a.com/x"),
         "signal_score": 0.2},
        {**_claim("Ghost", ["Chemdawg", "Afghani"], "https://b.com/y"),
         "signal_score": 0.95},
    ]
    assert de.prioritize_parents(["Haze", "Chemdawg"], claims=graded)[0] == (
        "Chemdawg"
    )
    # Junk candidates sort last but are never dropped from the result.
    ordered = de.prioritize_parents(["cross", "Haze"], claims=graded)
    assert sorted(ordered) == ["Haze", "cross"]
    assert ordered[0] == "Haze"


# ---------------------------------------------------------------------------
# 7. Extraction hygiene (deterministic)
# ---------------------------------------------------------------------------

def test_extractor_rejects_self_cross_and_prose_parents():
    from src.ingestion.research.extractor import extract_lineage

    base = {
        "title": "Blue Dream",
        "url": "https://a.com/x",
        "source": "test",
    }
    self_cross = extract_lineage(
        "Blue Dream",
        {**base, "snippet": "Blue Dream is a cross of Blue Dream and Haze"},
    )
    assert self_cross == []
    prose = extract_lineage(
        "Blue Dream",
        {**base, "snippet": "Blue Dream is a cross of genetics and together"},
    )
    assert prose == []
    alias_self = extract_lineage(
        "Girl Scout Cookies",
        {**base, "snippet": "Girl Scout Cookies is a cross of GSC and OG Kush"},
    )
    assert alias_self == []


def test_junk_parent_tokens_expanded():
    from src.ingestion.research.names import is_junk_parent_name

    for junk in ("cross", "genetics", "together", "plants", "strain"):
        assert is_junk_parent_name(junk) is True
    for real in ("Haze", "Blue Dream", "Northern Lights #5", "Chem D"):
        assert is_junk_parent_name(real) is False


# ---------------------------------------------------------------------------
# 8. KB wiring — advisory fields are stored and surfaced
# ---------------------------------------------------------------------------

def _run_with_advisory():
    return {
        "query": "Blue Dream",
        "run_id": "issue9-run",
        "started_at": 1,
        "completed_at": 2,
        "providers_used": ["test"],
        "sources_visited": [
            {
                "title": "Blue Dream lineage",
                "url": "https://a.com/x",
                "engine": "test",
                "source_kind": "forum_thread",
            }
        ],
        "lineage_claims": [
            {
                "child": "Blue Dream",
                "parent_a": "Haze",
                "parent_b": "Blueberry",
                "extra_parents": [],
                "source_url": "https://a.com/x",
                "source_title": "Blue Dream lineage",
                "source_engine": "test",
                "snippet_excerpt": "Blue Dream is a cross of Haze and Blueberry",
                "confidence": 0.8,
                "signal_score": 0.71,
                "signal_grade": "A",
                "relation_class": "direct_parentage",
                "decision_model": "liquid/lfm",
                "echo_flag": False,
            }
        ],
        "strain_meta": {},
    }


def test_kb_stores_and_surfaces_advisory_annotations():
    kb.merge_research_run(_run_with_advisory())
    kb.resolve_parent("haze", name="Haze")
    kb.resolve_parent("blueberry", name="Blueberry")

    edges = kb.edge_evidence("blue-dream")
    assert edges
    obs = edges[0]["observations"][0]
    assert obs["signal_score"] == 0.71
    assert obs["signal_grade"] == "A"
    assert obs["relation_class"] == "direct_parentage"
    assert obs["decision_model"] == "liquid/lfm"
    assert obs["echo_flag"] is False

    claims = [
        n for n in kb.get_neighborhood("blue-dream", depth=1)["nodes"]
        if n.get("type") == "Claim"
    ]
    assert claims
    data = claims[0]["data"]
    assert data["signal_grade"] == "A"
    assert data["signal_score"] == 0.71


def test_kb_advisory_columns_are_null_when_absent():
    run = _run_with_advisory()
    run["lineage_claims"][0].pop("signal_score")
    run["lineage_claims"][0].pop("signal_grade")
    run["lineage_claims"][0].pop("echo_flag")
    kb.merge_research_run(run)
    kb.resolve_parent("haze", name="Haze")
    kb.resolve_parent("blueberry", name="Blueberry")
    obs = kb.edge_evidence("blue-dream")[0]["observations"][0]
    assert obs["signal_score"] is None
    assert obs["signal_grade"] is None
    assert obs["echo_flag"] is None


def test_pending_parents_carries_a_constrained_suggestion():
    """A gated parent that closely resembles a real strain gets a pointer;
    the pointer is a real KB slug, never an invented one."""
    run = _run_with_advisory()
    run["lineage_claims"][0]["parent_a"] = "Blueberri"  # typo of Blueberry
    kb.merge_research_run(run)
    with kb.connect() as conn:
        kb.upsert_strain(conn, "Blueberry")
        conn.commit()

    pending = kb.pending_parents()
    by_slug = {p["parent_slug"]: p for p in pending["parents"]}
    assert "blueberri" in by_slug
    suggestion = by_slug["blueberri"]["suggestion"]
    assert suggestion is not None
    assert suggestion["slug"] == "blueberry"
    assert suggestion["name"] == "Blueberry"
    # Nothing is auto-resolved: the observation is still gated.
    assert pending["total_observations"] >= 1


def test_strain_conflicts_carries_advisory_class_and_grades():
    run = {
        "query": "Ghost",
        "run_id": "issue9-conflict",
        "started_at": 1,
        "completed_at": 2,
        "providers_used": ["test"],
        "sources_visited": [],
        "lineage_claims": [
            {
                "child": "Ghost", "parent_a": "Haze", "parent_b": "Blueberry",
                "extra_parents": [], "source_url": "https://a.com/1",
                "source_title": "a", "source_engine": "test",
                "snippet_excerpt": "Ghost = Haze x Blueberry", "confidence": 0.6,
                "signal_grade": "B", "signal_score": 0.5,
                "relation_class": "direct_parentage",
                "decision_model": "liquid/lfm",
            },
            {
                "child": "Ghost", "parent_a": "Chemdawg", "parent_b": "Afghani",
                "extra_parents": [], "source_url": "https://b.com/2",
                "source_title": "b", "source_engine": "test",
                "snippet_excerpt": "Ghost = Chemdawg x Afghani", "confidence": 0.6,
                "signal_grade": "A", "signal_score": 0.9,
                "relation_class": "direct_parentage",
                "decision_model": "liquid/lfm", "echo_flag": True,
            },
        ],
        "strain_meta": {},
    }
    kb.merge_research_run(run)
    for p in ("haze", "blueberry", "chemdawg", "afghani"):
        kb.resolve_parent(p, name=p.title())
    conflicts = kb.strain_conflicts("ghost")
    assert conflicts
    conflict = conflicts[0]
    assert conflict["conflict_class"] == "source_error"
    assert conflict["decision_model"] == de.DETERMINISTIC_MODEL
    graded = [
        s for t in conflict["tuples"] for s in t["sources"]
        if s["signal_grade"] is not None
    ]
    assert {s["signal_grade"] for s in graded} == {"A", "B"}
    assert any(s["echo_flag"] for s in graded)


# ---------------------------------------------------------------------------
# 9. The invariant: grades never gate writes or tiers
# ---------------------------------------------------------------------------

def test_grades_do_not_gate_merges_or_tiers():
    """Two-source claim whose advisory grade is NOISE still merges and still
    earns COMMUNITY_CONSENSUS from two independent domains — grades are
    decoration, the evidence rule is the trust system."""
    run = _run_with_advisory()
    run["sources_visited"].append(
        {"title": "Blue Dream lineage 2", "url": "https://b.com/y", "engine": "test"}
    )
    run["lineage_claims"].append({
        **run["lineage_claims"][0],
        "source_url": "https://b.com/y",
        "source_title": "Blue Dream lineage 2",
        "signal_score": 0.0,
        "signal_grade": "NOISE",
    })
    kb.merge_research_run(run)
    kb.resolve_parent("haze", name="Haze")
    kb.resolve_parent("blueberry", name="Blueberry")
    node = kb.get_strain("blue-dream")
    assert node["data"]["trust_tier"] == "COMMUNITY_CONSENSUS"
    # And the grade really was recorded as NOISE (proving it was ignored).
    edges = kb.edge_evidence("blue-dream")
    grades = {
        o["signal_grade"] for e in edges for o in e["observations"]
    }
    assert "NOISE" in grades


def test_claim_tier_and_annotate_ignore_advisory_fields():
    from src.ingestion.research.orchestrator import (
        annotate_claim_tiers,
        claim_tier,
    )

    # Grades are not even parameters of the tier rule.
    assert claim_tier("x", "a", "b", [], 2) == "COMMUNITY_CONSENSUS"
    assert claim_tier("x", "a", "b", [{"child": "x"}], 2) == "CONTRADICTED"
    assert claim_tier("x", "a", "b", [], 1) == "ANECDOTAL"
    assert claim_tier("x", "a", "b", [], 1) != "VERIFIED"

    payload = {
        "lineage_claims": [
            {
                "child": "x", "parent_a": "a", "parent_b": "b",
                "source_url": "https://a.com/1",
                "signal_grade": "NOISE", "signal_score": 0.0,
            },
            {
                "child": "x", "parent_a": "a", "parent_b": "b",
                "source_url": "https://b.com/2",
                "signal_grade": "NOISE", "signal_score": 0.0,
            },
        ],
        "disagreements": [],
    }
    annotate_claim_tiers(payload)
    assert {c["tier"] for c in payload["lineage_claims"]} == {
        "COMMUNITY_CONSENSUS"
    }


def test_verdicts_are_never_verified():
    """Sanity: no decision-engine vocabulary can ever spell VERIFIED."""
    blob = " ".join(de.SIGNAL_GRADES + de.RELATION_CLASSES + de.CONFLICT_CLASSES)
    assert "VERIFIED" not in blob.upper()


# ---------------------------------------------------------------------------
# 10. Direct adapter constraint — out-of-set grades are dropped
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("grade", ["A", "B", "C", "NOISE"])
def test_all_grades_are_in_the_closed_vocabulary(grade):
    assert grade in de.SIGNAL_GRADES
    assert de.grade_rank(grade) < len(de.SIGNAL_GRADES)
    assert de.grade_rank("bogus") == len(de.SIGNAL_GRADES)


# ---------------------------------------------------------------------------
# 11. Live junk repros (extractor hygiene)
# ---------------------------------------------------------------------------

def test_extractor_drops_the_three_live_junk_repros():
    from src.ingestion.research.extractor import _looks_like_name, extract_lineage

    repros = [
        (
            "Northern Lights",
            "Northern Light x Lavender by Speed Seeds",
            "Northern Light x Lavender by Speed Seeds — buy feminized seeds.",
        ),
        (
            "Purest Indica",
            "Sour Diesel x Purest Indica Regular Seeds",
            "Sour Diesel x Purest Indica Regular Seeds available now.",
        ),
        (
            "Thai Sativa",
            "Thai Cannabis Genetics: History and Origins",
            "Genetics: History and Origins of this famous cultivar.",
        ),
    ]
    for child, title, snippet in repros:
        claims = extract_lineage(
            child,
            {
                "title": title,
                "url": "https://shop.example.com/x",
                "snippet": snippet,
                "source": "test",
            },
        )
        assert claims == [], f"junk survived for {child}: {claims}"

    # Positive controls: real cultivar words and landrace descriptors pass.
    for good in (
        "Brazilian Sativa",
        "South Indian Indica",
        "Northern Lights #5",
        "Skunk #1",
        "Super Lemon Haze",
    ):
        assert _looks_like_name(good) is True, good

    real = extract_lineage(
        "Acapulco Gold",
        {
            "title": "Brazilian Sativa x South Indian Indica",
            "url": "https://wiki.example.com/x",
            "snippet": (
                "Acapulco Gold is a cross of Brazilian Sativa and "
                "South Indian Indica."
            ),
            "source": "test",
        },
    )
    assert ("Brazilian Sativa", "South Indian Indica") in {
        (c.parent_a, c.parent_b) for c in real
    }


# ---------------------------------------------------------------------------
# 12. Default model id is routable
# ---------------------------------------------------------------------------

def test_default_decision_model_is_routable(monkeypatch):
    monkeypatch.delenv("CRS_DECISION_MODEL", raising=False)
    assert de.decision_model_name() == "liquid/lfm-3-1.7b:free"
    assert "2-24b" not in de.decision_model_name()


# ---------------------------------------------------------------------------
# 13. evaluate_claims always stamps the deterministic fallback in place
# ---------------------------------------------------------------------------

def test_evaluate_stamps_fallback_on_invalid_model_json(monkeypatch):
    _use_adapter(monkeypatch, FakeAdapter(["this is not json at all"]))
    claims = [
        _claim("Blue Dream", ["Haze", "Blueberry"], "https://a.com/x"),
        _claim("Runtz", ["Cookies", "OG"], "https://b.com/y"),
    ]
    de.evaluate_claims(claims)
    for c in claims:
        assert c["signal_score"] is not None
        assert c["signal_grade"] in de.SIGNAL_GRADES
        assert c["relation_class"] in de.RELATION_CLASSES
        assert c["decision_model"] == de.DETERMINISTIC_MODEL


def test_evaluate_stamps_fallback_when_adapter_raises(monkeypatch):
    _use_adapter(monkeypatch, FakeAdapter([RuntimeError("boom")]))
    claims = [_claim("Blue Dream", ["Haze", "Blueberry"], "https://a.com/x")]
    de.evaluate_claims(claims)
    assert claims[0]["signal_score"] is not None
    assert claims[0]["signal_grade"] in de.SIGNAL_GRADES
    assert claims[0]["decision_model"] == de.DETERMINISTIC_MODEL


# ---------------------------------------------------------------------------
# 14. The orchestrator feeds real body text to echo detection
# ---------------------------------------------------------------------------

def _echo_provider(results):
    from src.ingestion.research.providers import ProviderResult

    class _Provider:
        name = "fake"

        def search(self, query, limit=8):
            return [ProviderResult(**r) for r in results]

    return _Provider()


def test_orchestrator_echoes_copied_bodies_with_different_titles(monkeypatch):
    from src.ingestion.research import orchestrator as orch_mod
    from src.ingestion.research.orchestrator import ResearchOrchestrator

    monkeypatch.setattr(orch_mod, "llm_configured", lambda: False)
    provider = _echo_provider(
        [
            {
                "title": "Blue Dream lineage",
                "url": "https://a.com/x",
                "snippet": _ECHO_TEXT,
                "source": "fake",
            },
            {
                "title": "A totally different heading",
                "url": "https://b.com/y",
                "snippet": _ECHO_TEXT,
                "source": "fake",
            },
        ]
    )
    run = ResearchOrchestrator(
        providers=[provider], max_depth=0
    ).run("Blue Dream")
    assert run.error is None
    assert run.echo_urls
    echoed = {r["url"] for r in run.sources_visited if r.get("echo_flag")}
    assert echoed == set(run.echo_urls)


def test_orchestrator_does_not_flag_different_bodies_with_same_title(monkeypatch):
    from src.ingestion.research import orchestrator as orch_mod
    from src.ingestion.research.orchestrator import ResearchOrchestrator

    monkeypatch.setattr(orch_mod, "llm_configured", lambda: False)
    provider = _echo_provider(
        [
            {
                "title": "Blue Dream lineage",
                "url": "https://a.com/x",
                "snippet": _ECHO_TEXT,
                "source": "fake",
            },
            {
                "title": "Blue Dream lineage",
                "url": "https://b.com/y",
                "snippet": (
                    "Northern Lights is a pure indica landrace from afghanistan "
                    "stabilized in holland and prized for resin production "
                    "with a short flowering window and dense buds"
                ),
                "source": "fake",
            },
        ]
    )
    run = ResearchOrchestrator(
        providers=[provider], max_depth=0
    ).run("Blue Dream")
    assert run.error is None
    assert run.echo_urls == []
    assert not any(r.get("echo_flag") for r in run.sources_visited)


# ---------------------------------------------------------------------------
# 15. Deduped claims refresh advisory shading (never the assertion)
# ---------------------------------------------------------------------------

def test_deduped_claim_refreshes_advisory_only():
    base = _run_with_advisory()
    for key in (
        "signal_score", "signal_grade", "relation_class", "decision_model",
        "echo_flag",
    ):
        base["lineage_claims"][0].pop(key)
    kb.merge_research_run(base)

    with kb.connect() as conn:
        row = conn.execute(
            "SELECT id, value, trust_tier, created_at, signal_grade FROM claims "
            "WHERE child_slug='blue-dream'"
        ).fetchone()
        assert row is not None
        claim_id = row["id"]
        original = (row["value"], row["trust_tier"], row["created_at"])
        assert row["signal_grade"] is None

    # Re-merge the identical assertion, this time with verdicts.
    kb.merge_research_run(_run_with_advisory())

    with kb.connect() as conn:
        row = conn.execute(
            "SELECT value, trust_tier, created_at, signal_grade, signal_score, "
            "relation_class, decision_model FROM claims WHERE id=?",
            (claim_id,),
        ).fetchone()
    assert row["signal_grade"] == "A"
    assert row["signal_score"] == 0.71
    assert row["relation_class"] == "direct_parentage"
    assert row["decision_model"] == "liquid/lfm"
    # Only advisory columns moved.
    assert (row["value"], row["trust_tier"], row["created_at"]) == original

    kb.resolve_parent("haze", name="Haze")
    kb.resolve_parent("blueberry", name="Blueberry")
    claims = [
        n for n in kb.get_neighborhood("blue-dream", depth=1)["nodes"]
        if n["type"] == "Claim"
    ]
    assert claims
    assert claims[0]["data"]["signal_grade"] == "A"


def test_claim_node_backfills_advisory_from_lineage_sources():
    kb.merge_research_run(_run_with_advisory())
    kb.resolve_parent("haze", name="Haze")
    kb.resolve_parent("blueberry", name="Blueberry")
    # Simulate a claim row that predates the decision engine: its own
    # advisory columns are NULL while the raw observations carry verdicts.
    with kb.connect() as conn:
        conn.execute(
            "UPDATE claims SET signal_score=NULL, signal_grade=NULL, "
            "relation_class=NULL, decision_model=NULL, echo_flag=NULL"
        )
        conn.commit()
    claims = [
        n for n in kb.get_neighborhood("blue-dream", depth=1)["nodes"]
        if n["type"] == "Claim"
    ]
    assert claims
    data = claims[0]["data"]
    assert data["signal_grade"] == "A"
    assert data["signal_score"] == 0.71
    assert data["relation_class"] == "direct_parentage"


# ---------------------------------------------------------------------------
# 16. Shadow-eval script: read-only, grades in memory, KB untouched
# ---------------------------------------------------------------------------

def test_eval_script_is_read_only_and_grades_in_memory():
    kb_path = Path(os.environ["CRS_KB_PATH"])
    kb.merge_research_run(_run_with_advisory())
    kb.resolve_parent("haze", name="Haze")
    kb.resolve_parent("blueberry", name="Blueberry")
    before = (kb_path.stat().st_size, kb_path.stat().st_mtime_ns)

    script = Path(__file__).resolve().parents[2] / "scripts" / "eval_decision_engine.py"
    proc = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    assert proc.returncode == 0, proc.stderr
    assert "in-memory grade" in proc.stdout
    assert "KB unchanged: yes" in proc.stdout
    after = (kb_path.stat().st_size, kb_path.stat().st_mtime_ns)
    assert after == before, "the eval script modified the KB"


# ---------------------------------------------------------------------------
# 17. Recursion budget slice is independent of advisory scores
# ---------------------------------------------------------------------------

def test_recursion_budget_slice_is_chosen_before_advisory_ordering(monkeypatch):
    """DFS recursion shares a global max_nodes budget, so System One advisory
    scores must NEVER reorder or veto recursion — discovery order alone decides
    which parents are researched."""
    from src.ingestion.research import orchestrator as orch_mod
    from src.ingestion.research.orchestrator import ResearchOrchestrator
    from src.ingestion.research.providers import ProviderResult

    called = {"n": 0}
    researched = []

    def spy(parents, **kwargs):
        called["n"] += 1
        return list(reversed(list(parents)))

    monkeypatch.setattr(de, "prioritize_parents", spy)
    monkeypatch.setattr(orch_mod, "llm_configured", lambda: False)

    class Provider:
        name = "fake"

        def search(self, query, limit=8):
            researched.append(query)
            if query.lower().startswith("blue dream"):
                return [
                    ProviderResult(
                        title="Blue Dream",
                        url="https://a.com/subject",
                        snippet=(
                            "Blue Dream is a cross of Haze and Blueberry, "
                            "a cannabis strain."
                        ),
                        source="fake",
                    )
                ]
            return []

    orch = ResearchOrchestrator(
        providers=[Provider()], max_depth=1, max_nodes=1
    )
    run = orch.run("Blue Dream")
    assert run.error is None
    assert called["n"] == 0
    assert "haze" in orch._nodes_visited
    assert "blueberry" not in orch._nodes_visited
    assert orch._nodes_visited == {"haze"}


# ---------------------------------------------------------------------------
# 18. Echo detection keeps the longest observed body per URL
# ---------------------------------------------------------------------------

def test_echo_keeps_longest_observed_body_over_short_excerpt(monkeypatch):
    from src.ingestion.research.orchestrator import (
        ResearchOrchestrator,
        ResearchRun,
    )

    body = (
        "Blue Dream is a cross of Haze and Blueberry first bred in california "
        "by a breeder who kept the exact recipe secret for many years and it "
        "went on to become one of the most popular cultivars worldwide"
    )
    run = ResearchRun(query="Blue Dream", run_id="echo-longest", started_at=1)
    run.sources_visited = [
        {"title": "Blue Dream lineage", "url": "https://a.com/x", "engine": "test"},
        {"title": "Blue Dream lineage", "url": "https://b.com/y", "engine": "test"},
    ]
    # Two domains copied the SAME body…
    run.source_text = {"https://a.com/x": body, "https://b.com/y": body}
    # …but the extractor captured different, much shorter excerpts.
    run.lineage_claims = [
        LineageClaim(
            child="Blue Dream", parent_a="Haze", parent_b="Blueberry",
            source_url="https://a.com/x", source_title="Blue Dream lineage",
            source_engine="test", snippet_excerpt="Blue Dream = Haze x Blueberry",
        ),
        LineageClaim(
            child="Blue Dream", parent_a="Haze", parent_b="Blueberry",
            source_url="https://b.com/y", source_title="Blue Dream lineage",
            source_engine="test", snippet_excerpt="BD comes from Haze and Blueberry",
        ),
    ]
    monkeypatch.setattr(de, "resolve_adapter", lambda: None)
    ResearchOrchestrator(providers=[], max_depth=0)._annotate_system_one(run)
    assert run.echo_urls, "identical long bodies must still flag as echoes"


# ---------------------------------------------------------------------------
# 19. Shadow-eval reconstructs complete parent-set assertions
# ---------------------------------------------------------------------------

def _load_eval_module():
    import importlib.util

    script = (
        Path(__file__).resolve().parents[2] / "scripts" / "eval_decision_engine.py"
    )
    spec = importlib.util.spec_from_file_location("eval_decision_engine", script)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _obs(child_slug, parent_slug, parent_name, url, excerpt):
    return {
        "child_slug": child_slug,
        "parent_slug": parent_slug,
        "parent_name": parent_name,
        "child_name": child_slug.title(),
        "source_url": url,
        "source_title": "t",
        "joined_title": "t",
        "engine": "test",
        "excerpt": excerpt,
        "confidence": 0.7,
        "source_kind": "forum_thread",
        "label": 1,
        "quarantined": 0,
        "quarantine_reason": None,
        "observed_at": 1,
        "signal_score": None,
        "signal_grade": None,
        "relation_class": None,
        "decision_model": None,
        "echo_flag": None,
    }


def test_eval_reconstructs_parent_sets_from_observations():
    mod = _load_eval_module()
    rows = [
        _obs("blue-dream", "haze", "Haze", "https://a.com/x", "ld" * 200),
        _obs("blue-dream", "blueberry", "Blueberry", "https://a.com/x", "short"),
        _obs("blue-dream", "afghani", "Afghani", "https://b.com/y", "x" * 400),
        _obs("blue-dream", "durban", "Durban", "https://b.com/y", "y" * 400),
    ]
    claims, sources, claim_rows = mod._build_claims(rows)
    assert len(claims) == 2
    assert len(sources) == 2
    assert len(claim_rows) == 2
    first, second = claims
    assert (first["parent_a"], first["parent_b"]) == ("Haze", "Blueberry")
    assert (second["parent_a"], second["parent_b"]) == ("Afghani", "Durban")
    assert [len(g) for g in claim_rows] == [2, 2]
    assert [s["url"] for s in sources] == ["https://a.com/x", "https://b.com/y"]
    # The longest body observed for a URL backs echo detection.
    assert len(sources[0]["snippet"]) == 400


# ---------------------------------------------------------------------------
# 20. Advisory fallback is scoped to the claim's own parent set
# ---------------------------------------------------------------------------

def test_claim_node_scopes_advisory_to_the_claims_own_parent_set():
    run = {
        "query": "Blue Dream",
        "run_id": "issue9-parentset",
        "started_at": 1,
        "completed_at": 2,
        "providers_used": ["test"],
        "sources_visited": [
            {
                "title": "Blue Dream lineage",
                "url": "https://a.com/x",
                "engine": "test",
                "source_kind": "forum_thread",
            }
        ],
        "lineage_claims": [
            {
                "child": "Blue Dream", "parent_a": "Haze",
                "parent_b": "Blueberry", "extra_parents": [],
                "source_url": "https://a.com/x",
                "source_title": "Blue Dream lineage", "source_engine": "test",
                "snippet_excerpt": "Blue Dream = Haze x Blueberry",
                "confidence": 0.8, "signal_score": 0.9, "signal_grade": "A",
                "relation_class": "direct_parentage", "decision_model": "m",
                "echo_flag": False,
            },
            {
                "child": "Blue Dream", "parent_a": "Afghani",
                "parent_b": "Durban", "extra_parents": [],
                "source_url": "https://a.com/x",
                "source_title": "Blue Dream lineage", "source_engine": "test",
                "snippet_excerpt": "Blue Dream = Afghani x Durban",
                "confidence": 0.4, "signal_score": 0.2, "signal_grade": "C",
                "relation_class": "speculative", "decision_model": "m",
            },
        ],
        "strain_meta": {},
    }
    kb.merge_research_run(run)
    for p in ("haze", "blueberry", "afghani", "durban"):
        kb.resolve_parent(p, name=p.title())

    with kb.connect() as conn:
        assert [
            r["signal_grade"]
            for r in conn.execute("SELECT signal_grade FROM claims ORDER BY id")
        ] == ["A", "C"]

    # Simulate rows that predate the decision engine: claim advisory NULL.
    # Add a second unambiguous single-assertion URL (https://b.com/y) plus a
    # non-LINEAGE claim. Ambiguous multi-assertion URLs (https://a.com/x)
    # MUST NOT infer a grade from mixed pairwise rows; unambiguous single-
    # assertion URLs DO; non-LINEAGE never.
    kb.merge_research_run({
        "query": "Blue Dream",
        "run_id": "issue9-parentset-unambig",
        "started_at": 3,
        "completed_at": 4,
        "providers_used": ["test"],
        "sources_visited": [
            {
                "title": "Blue Dream single",
                "url": "https://b.com/y",
                "engine": "test",
                "source_kind": "forum_thread",
            }
        ],
        "lineage_claims": [
            {
                "child": "Blue Dream", "parent_a": "Haze",
                "parent_b": "Blueberry", "extra_parents": [],
                "source_url": "https://b.com/y",
                "source_title": "Blue Dream single", "source_engine": "test",
                "snippet_excerpt": "Blue Dream = Haze x Blueberry",
                "confidence": 0.85, "signal_score": 0.92, "signal_grade": "A",
                "relation_class": "direct_parentage", "decision_model": "m",
                "echo_flag": False,
            },
        ],
        "strain_meta": {},
    })
    with kb.connect() as conn:
        conn.execute(
            "UPDATE claims SET signal_score=NULL, signal_grade=NULL, "
            "relation_class=NULL, decision_model=NULL, echo_flag=NULL"
        )
        kb.record_claim(
            conn, "blue-dream", "SUMMARY", "Blue Dream is popular",
            source_url="https://b.com/y",
        )
        conn.commit()

    claim_nodes = [
        n["data"]
        for n in kb.get_neighborhood("blue-dream", depth=1)["nodes"]
        if n["type"] == "Claim"
    ]
    ambig_a = [
        d for d in claim_nodes
        if d.get("source_url") == "https://a.com/x" and d.get("type") == "LINEAGE"
    ]
    assert len(ambig_a) == 2
    assert all(d["signal_grade"] is None for d in ambig_a)

    unambig_b = [
        d for d in claim_nodes
        if d.get("source_url") == "https://b.com/y" and d.get("type") == "LINEAGE"
    ]
    assert len(unambig_b) == 1
    assert unambig_b[0]["signal_grade"] == "A"

    non_lineage = [
        d for d in claim_nodes
        if d.get("source_url") == "https://b.com/y" and d.get("type") == "SUMMARY"
    ]
    assert len(non_lineage) == 1
    assert non_lineage[0]["signal_grade"] is None
    assert non_lineage[0]["signal_score"] is None
