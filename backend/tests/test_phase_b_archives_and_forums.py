"""Archive URL unwrapping, source classification, and KB source provenance tests."""
from __future__ import annotations

import pytest

from src.graph import kb
from src.graph.agreement import (
    classify_source_kind,
    independent_domains,
    is_synthesized_url,
    parse_wayback_url,
    registrable_domain,
    unwrap_archive_url,
)

_WAYBACK_TS = "20110601123456"
_WAYBACK_EPOCH = 1306931696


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
    for url in (
        "https://archive.org/details/some-book",
        "https://archive.org/stream/some-book/page/1",
    ):
        assert unwrap_archive_url(url) == url
        assert registrable_domain(url) == "archive.org"


def test_wayback_wrapping_a_synthesized_url_has_no_domain():
    url = "https://web.archive.org/web/20200101000000/tavily://answer/xyz"
    assert unwrap_archive_url(url) == "tavily://answer/xyz"
    assert registrable_domain(url) is None


def test_parse_wayback_url_round_trip():
    snapshot = (
        f"https://web.archive.org/web/{_WAYBACK_TS}id_/"
        "http://www.overgrow.com/edge/showthread.php?t=1"
    )
    original, wayback, epoch = parse_wayback_url(snapshot)
    assert original == "http://www.overgrow.com/edge/showthread.php?t=1"
    assert wayback == snapshot
    assert epoch == _WAYBACK_EPOCH


def test_parse_wayback_url_rejects_non_wayback_and_bad_timestamp():
    assert parse_wayback_url("https://www.icmag.com/threads/x") is None
    parsed = parse_wayback_url("https://web.archive.org/web/99999999/http://x.test/a")
    assert parsed is not None
    assert parsed[2] is None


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


def test_nested_wayback_unwraps_recursively_to_one_domain():
    url = (
        "https://web.archive.org/web/2020/"
        "https://web.archive.org/web/2010/https://leafly.com/x"
    )
    assert unwrap_archive_url(url) == "https://leafly.com/x"
    assert registrable_domain(url) == "leafly.com"
    assert independent_domains([url, "https://leafly.com/x"]) == {"leafly.com"}


def test_is_synthesized_url_unwraps_nested_wayback():
    wrapped = (
        "https://web.archive.org/web/2020/"
        "https://web.archive.org/web/2010/tavily://answer/xyz"
    )
    assert is_synthesized_url(wrapped) is True
    assert registrable_domain(wrapped) is None
    assert is_synthesized_url("https://leafly.com/x") is False


def test_classify_source_kind():
    assert classify_source_kind("https://en.wikipedia.org/wiki/Skunk") == "wiki"
    assert classify_source_kind("https://www.icmag.com/threads/123") == "forum_thread"
    assert (
        classify_source_kind(
            f"https://web.archive.org/web/{_WAYBACK_TS}id_/http://www.overgrow.com/edge/x"
        )
        == "forum_archive"
    )
    assert classify_source_kind("https://en.seedfinder.eu/strain-info/Skunk/") == "lineage_db"
    assert classify_source_kind("https://archive.org/details/book") == "archive_text"
    assert classify_source_kind("tavily://answer/x") == "synthesized"
    assert classify_source_kind("https://leafly.com/strains/og-kush") == "web"


def _run_with_archived_forum():
    archived = (
        f"https://web.archive.org/web/{_WAYBACK_TS}id_/"
        "http://www.overgrow.com/edge/showthread.php?t=1"
    )
    return {
        "query": "Blue Dream",
        "run_id": "prov-run",
        "started_at": 1,
        "completed_at": 2,
        "providers_used": ["searxng"],
        "sources_visited": [
            {
                "title": "Archived Overgrow",
                "url": archived,
                "engine": "searxng",
                "source_kind": "forum_archive",
                "author_handle": "alice",
                "published_at": "2011-06-01",
                "wayback_url": f"https://web.archive.org/web/{_WAYBACK_TS}/http://www.overgrow.com/edge/showthread.php?t=1",
                "archived_at": _WAYBACK_EPOCH,
            }
        ],
        "lineage_claims": [
            {
                "child": "Blue Dream",
                "parent_a": "blueberry",
                "parent_b": "haze",
                "extra_parents": [],
                "source_url": archived,
                "source_title": "Archived Overgrow",
                "source_engine": "searxng",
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
    assert row["wayback_url"].startswith(f"https://web.archive.org/web/{_WAYBACK_TS}/")
    assert row["archived_at"] == _WAYBACK_EPOCH


def test_edge_evidence_and_neighborhood_surface_provenance():
    kb.merge_research_run(_run_with_archived_forum())
    kb.resolve_parent("blueberry", name="Blueberry")
    kb.resolve_parent("haze", name="Haze")
    edges = kb.edge_evidence("blue-dream")
    assert edges and edges[0]["observations"][0]["source_kind"] == "forum_archive"
    nb = kb.get_neighborhood("blue-dream", depth=1)
    claims = [n for n in nb["nodes"] if n.get("type") == "Claim"]
    assert claims and claims[0]["data"]["source_kind"] == "forum_archive"


def test_merge_refuses_wayback_wrapped_synthesized_url():
    arch = "https://web.archive.org/web/2020id_/tavily://answer/xyz"
    kb.merge_research_run({
        "query": "ghost",
        "run_id": "synth-run",
        "started_at": 1,
        "completed_at": 2,
        "providers_used": ["searxng"],
        "sources_visited": [{"title": "Answer", "url": arch, "engine": "searxng"}],
        "lineage_claims": [{
            "child": "ghost",
            "parent_a": "blueberry",
            "parent_b": "haze",
            "extra_parents": [],
            "source_url": arch,
            "source_title": "Answer",
            "source_engine": "searxng",
            "snippet_excerpt": "Ghost = Blueberry x Haze",
            "confidence": 0.7,
            "raw_text": "",
        }],
        "strain_meta": {},
    })
    with kb.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM strains").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM lineage_edges").fetchone()[0] == 0
