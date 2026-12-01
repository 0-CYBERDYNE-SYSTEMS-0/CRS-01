"""Research orchestrator — fan out, extract, dedupe, recurse, persist.

Public API:
    ResearchOrchestrator().run(query) → ResearchRun

A ResearchRun carries:
  - lineage_graph: ReactFlow-shaped nodes/edges (Strain, Claim)
  - lineage_claims: structured LineageClaim list (with sources, extra_parents)
  - consensus: per-parent-tuple count of independent sources
  - disagreements: tuples where 2+ sources assert DIFFERENT parents
  - strain_meta: per-strain metadata from LLM (summary, type, breeder, THC)
  - stages: hunter/connector/verifier progress summaries
  - sources_visited: every URL hit (clickable from the UI)
  - raw_responses: provider responses captured for chain-of-custody

Extraction is hybrid: LLM (when OPENAI_API_KEY is set) reads the collected
results and returns structured JSON with source_index anchoring; the regex
extractor runs as fallback or complement. No claim is kept without a
verifiable source URL.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..ledger import ledger_path
from ...graph.agreement import any_parent_sets_conflict, independent_domains
from ...graph.kb import canonical_display_name, normalize_slug
from . import decision_engine, page_fetcher
from .providers import (
    PRIMARY_HISTORY_DOMAINS,
    ProviderResult,
    get_archive_providers,
    get_research_providers,
)
from .extractor import (
    LineageClaim,
    extract_lineage,
    consensus as consensus_for,
)
from .llm_extractor import extract_with_llm, llm_configured
from .wikipedia_full import fetch_wikipedia_full
from .names import (
    _looks_like_cannabis,
    canonical_strain_name,
    is_junk_child_name,
    is_junk_parent_name,
)

logger = logging.getLogger(__name__)


# Defaults — overridden by env vars
MAX_DEPTH = int(os.environ.get("CRS_RESEARCH_MAX_DEPTH", "2"))
MAX_NODES = int(os.environ.get("CRS_RESEARCH_MAX_NODES", "30"))
PER_QUERY_LIMIT = int(os.environ.get("CRS_RESEARCH_PER_QUERY_LIMIT", "8"))
# Bound on full-page enrichment fetches per run (subject/depth-0 only).
MAX_PAGE_FETCHES = 6
# One ledger path, resolved through ingestion.ledger (kept as a module
# constant: tests patch this name to redirect appends + raw dumps).
LEDGER_PATH = ledger_path()


def _source_row(result: ProviderResult) -> Dict[str, Any]:
    """Build a ``sources_visited`` row, carrying provenance when present.

    ``source_kind`` / ``wayback_url`` are only added for results that
    actually observed them (archive sweeps, enriched pages) so plain web
    hits keep their lean shape.
    """
    row: Dict[str, Any] = {
        "title": result.title,
        "url": result.url,
        "engine": result.source,
    }
    for key in ("source_kind", "author_handle", "published_at", "wayback_url"):
        value = getattr(result, key, None)
        if value:
            row[key] = value
    if getattr(result, "archived_at", None) is not None:
        row["archived_at"] = result.archived_at
    return row


def _enrichment_candidates(
    results: List[ProviderResult],
) -> List[ProviderResult]:
    """Order results worth a full-page fetch, best bets first.

    Snippet-less Perplexity citations (search hits the answer provider never
    returned text for) and lineage databases come first, then forum threads
    and archives, then any thin snippet.
    """
    ranked: List[Tuple[int, ProviderResult]] = []
    seen: Set[str] = set()
    for r in results:
        if not r.url or r.url in seen:
            continue
        seen.add(r.url)
        kind = r.source_kind or page_fetcher.classify_source_kind(r.url)
        snippet = (r.snippet or "").strip()
        if r.source == "perplexity" and not snippet:
            rank = 0
        elif kind == "lineage_db":
            rank = 1
        elif kind in ("forum_thread", "forum_archive"):
            rank = 2
        elif len(snippet) < 500:
            rank = 3
        else:
            continue
        ranked.append((rank, r))
    ranked.sort(key=lambda item: item[0])
    return [r for _, r in ranked]


@dataclass
class ResearchRun:
    query: str
    run_id: str
    started_at: int
    completed_at: int = 0
    providers_used: List[str] = field(default_factory=list)
    sources_visited: List[Dict[str, str]] = field(default_factory=list)
    lineage_claims: List[LineageClaim] = field(default_factory=list)
    consensus: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    disagreements: List[Dict[str, Any]] = field(default_factory=list)
    lineage_graph: Dict[str, Any] = field(default_factory=dict)
    strain_meta: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    stages: List[Dict[str, Any]] = field(default_factory=list)
    raw_dir: Optional[str] = None
    error: Optional[str] = None
    # Accumulated LLM spend for the whole run (all recursion steps): token
    # counts from every provider usage block. Counted even when a response
    # fails to parse or the run errors out — spend happened either way.
    llm_usage: Dict[str, Any] = field(default_factory=dict)
    # Provider-cache hits/misses for this run (HTTP skipped vs live fetch).
    cache_usage: Dict[str, Any] = field(default_factory=dict)
    # System One advisory pass (Issue #9): echo clusters across registrable
    # domains. Shading/ordering only — never a trust signal.
    echo_clusters: List[Dict[str, Any]] = field(default_factory=list)
    echo_urls: List[str] = field(default_factory=list)
    # URL → observed page text (provider snippet / claim excerpt). Internal
    # only — deliberately NOT serialized in ``to_dict``: the echo detector
    # needs the body text, while ``sources_visited`` stays a lean
    # title/url/engine row for the API payload.
    source_text: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query": self.query,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "providers_used": self.providers_used,
            "sources_visited": self.sources_visited,
            "lineage_claims": [c.to_dict() for c in self.lineage_claims],
            "consensus": self.consensus,
            "disagreements": self.disagreements,
            "lineage_graph": self.lineage_graph,
            "strain_meta": self.strain_meta,
            "stages": self.stages,
            "raw_dir": self.raw_dir,
            "error": self.error,
            "llm_usage": self.llm_usage,
            "cache_usage": self.cache_usage,
            "echo_clusters": self.echo_clusters,
            "echo_urls": self.echo_urls,
        }


# Strong cannabis-only signals. Generic terms like "hybrid", "genetics", or
# "breed" describe any plant (a citrus page says "a hybrid of pomelo and
# orange"), so they can't gate recursed parents. These tokens mean cannabis.
_STRONG_CANNABIS_HINTS = (
    "cannabis", "marijuana", "hemp", "thc", "cbd", "cannabinoid",
    "terpene", "indica", "sativa", "ruderalis", "kush", "haze",
    "strain", "cultivar", "pot strain", "bud", "weed", "cannabies",
)


def _looks_strongly_cannabis(title: str, snippet: str) -> bool:
    haystack = f"{title} {snippet}".lower()
    return any(h in haystack for h in _STRONG_CANNABIS_HINTS)


# ---------------------------------------------------------------------------
# Backend tier authority — the ONLY tier derivation for fresh claims.
#
# The frontend must not re-derive tiers client-side: each lineage claim in
# the run payload carries the tier the KB's own rules imply. Pure functions
# (no DB, no network) so the rule is directly testable.
# ---------------------------------------------------------------------------

def claim_tier(
    child: str,
    parent_a: str,
    parent_b: str,
    disagreements: List[Dict[str, Any]],
    tuple_domain_count: int,
) -> str:
    """Tier for one fresh claim, same semantics as the KB's recompute()
    (both import backend/src/graph/agreement.py — the single implementation):
    CONTRADICTED when the child has any conflicting parent-set assertion in
    this run, COMMUNITY_CONSENSUS when this child's parent-tuple is backed
    by 2+ independent registrable domains (never URLs, never
    provider-synthesized answers), else ANECDOTAL. VERIFIED is never
    returned — human-only per the locked 2026-08-19 agreement."""
    child_l = (child or "").strip().lower()
    for d in disagreements or []:
        if (d.get("child") or "").strip().lower() == child_l:
            return "CONTRADICTED"
    if tuple_domain_count >= 2:
        return "COMMUNITY_CONSENSUS"
    return "ANECDOTAL"


def _claim_dedupe_key(
    child: str, parents: List[str], source_url: str
) -> Tuple[str, frozenset, str]:
    """Identity of one assertion for within-run dedupe.

    Keyed on the CHILD, the parent-SET (order-insensitive), and the source
    URL. Deduping on parents alone across every source and child silently
    dropped corroborating independent domains (and let a synthesized
    ``tavily://answer`` at index 0 swallow the real websites behind it).
    Two different URLs asserting the same (child, parents) both survive;
    the same URL asserting ``A × B`` and ``B × A`` for one child dedupes.
    """
    return (
        (child or "").strip().lower(),
        frozenset(p.strip().lower() for p in parents if p and p.strip()),
        (source_url or "").strip().lower(),
    )


def _claim_tuple_key(c: Any) -> Tuple[str, frozenset]:
    """Order-independent identity of one claim's parent-set assertion.

    Keyed on the CHILD plus the FULL parent set (``parent_a``, ``parent_b``,
    and every ``extra_parents`` entry) as an order-insensitive frozenset,
    empty parents dropped. Two sources asserting ``A × B`` and ``B × A`` for
    one child describe the SAME tuple and must pool domains; ``A × B × C``
    and ``A × B × D`` are different assertions and must not. Handles both
    ``LineageClaim`` objects and plain claim dicts.
    """

    def _get(field: str) -> str:
        return str(c.get(field, "") if isinstance(c, dict) else getattr(c, field, ""))

    extra = (
        c.get("extra_parents")
        if isinstance(c, dict)
        else getattr(c, "extra_parents", [])
    ) or []
    raw_parents = [_get("parent_a"), _get("parent_b"), *list(extra)]
    parents = frozenset(p.strip().lower() for p in raw_parents if p.strip())
    return _get("child").strip().lower(), parents


def _tuple_domain_counts(claims: List[Any]) -> Dict[Tuple[str, frozenset], int]:
    """Independent registrable domains per (child, parent-SET).

    Deliberately child-scoped AND order-insensitive over the FULL parent
    set (including ``extra_parents``): the run-level ``consensus`` map is
    keyed by parents alone (it is an API payload), so two different children
    sharing a parent pair would pool counts there and mint an unearned
    COMMUNITY_CONSENSUS on a single-source claim. Accepts both LineageClaim
    objects and plain claim dicts.
    """
    counts: Dict[Tuple[str, frozenset], set] = {}
    for c in claims or []:
        url = (
            str(c.get("source_url", ""))
            if isinstance(c, dict)
            else str(getattr(c, "source_url", ""))
        ).strip()
        if not url:
            continue
        counts.setdefault(_claim_tuple_key(c), set()).add(url)
    return {k: len(independent_domains(v)) for k, v in counts.items()}


def annotate_claim_tiers(run_payload: Dict[str, Any]) -> None:
    """Stamp a backend-computed ``tier`` onto every entry of a run payload's
    ``lineage_claims`` (in place). Operates on the plain dict shape so it can
    be exercised without a live run."""
    claims = run_payload.get("lineage_claims") or []
    disagreements = run_payload.get("disagreements") or []
    counts = _tuple_domain_counts(claims)
    for c in claims:
        c["tier"] = claim_tier(
            c.get("child", ""),
            c.get("parent_a", ""),
            c.get("parent_b", ""),
            disagreements,
            counts.get(_claim_tuple_key(c), 0),
        )


class ResearchOrchestrator:
    def __init__(
        self,
        providers: Optional[List[Any]] = None,
        max_depth: int = MAX_DEPTH,
        max_nodes: int = MAX_NODES,
        per_query_limit: int = PER_QUERY_LIMIT,
        ledger_path: Optional[Path] = None,
        enrich_pages: bool = True,
        archive_providers: Optional[List[Any]] = None,
    ) -> None:
        self.providers = providers if providers is not None else get_research_providers()
        # Archive discovery (Wayback CDX / Internet Archive) is depth-0 only.
        # An explicit ``archive_providers`` wins. Otherwise, when the caller
        # injected ``providers`` (unit tests / deterministic runs), do NOT
        # silently reach for the network: default to none. Only the genuine
        # production path (no providers injected) discovers them from env.
        if archive_providers is not None:
            self.archive_providers = list(archive_providers)
        elif providers is not None:
            self.archive_providers = []
        else:
            self.archive_providers = get_archive_providers()
        self.max_depth = max_depth
        self.max_nodes = max_nodes
        self.per_query_limit = per_query_limit
        self.ledger_path = ledger_path or LEDGER_PATH
        # Full-page enrichment is depth-0 only and still gated by
        # CRS_PAGE_FETCH_ENABLED; the test suite disables that flag and
        # monkeypatches page_fetcher.fetch_and_extract.
        self.enrich_pages = enrich_pages
        self._urls_seen: Set[str] = set()
        self._nodes_visited: Set[str] = set()

    @staticmethod
    def _filter_cannabis_results(
        results: List[ProviderResult], is_subject: bool
    ) -> List[ProviderResult]:
        """Drop off-topic hits so querying a parent that shares a name with a
        fruit (e.g. 'Grapefruit') doesn't pull in citrus lineage.

        - Subject query (``is_subject=True``): lenient filter + keep the top
          hit as a fallback so an obscure strain still yields something.
        - Recursed parent (``is_subject=False``): strict cannabis-only filter
          (strong tokens like thc/strain/kush/indica), no fallback — an honest
          empty beats false fruit lineage.
        """
        if is_subject:
            kept: List[ProviderResult] = [
                r
                for r in results
                if _looks_like_cannabis(r.title or "", None, r.snippet or "")
            ]
            if not kept and results:
                kept = [results[0]]
        else:
            kept = [
                r
                for r in results
                if _looks_like_cannabis(r.title or "", None, r.snippet or "")
                and _looks_strongly_cannabis(r.title or "", r.snippet or "")
            ]
        if len(kept) != len(results):
            logger.info(
                "cannabis filter: %.0f/%.0f results kept (subject=%s)",
                len(kept), len(results), is_subject,
            )
        return kept

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------
    @staticmethod
    def _stamp_cache_usage(run: "ResearchRun", before: Dict[str, int]) -> None:
        from .provider_cache import counters as cache_counters

        try:
            after = cache_counters()
        except Exception:
            logger.debug("provider cache counters unavailable", exc_info=True)
            return
        run.cache_usage = {
            "hits": max(0, after.get("hits", 0) - before.get("hits", 0)),
            "misses": max(0, after.get("misses", 0) - before.get("misses", 0)),
        }

    def _annotate_system_one(self, run: "ResearchRun") -> None:
        """Attach System One's advisory verdicts to a finished run (in place).

        Echo clusters → claim grades → source triage, in that order (grades
        want the echo verdicts). Wrapped so a decision-engine failure can
        never fail the research run: the deterministic fallbacks inside
        decision_engine are already total, and this guard covers the rest.
        Advisory means advisory — nothing here changes what gets written,
        and nothing here touches claim_tier().
        """
        try:
            # Echo detection must see the page text, not just the row title:
            # two sites scraping one body are an echo even when they retitle
            # it, and two sites sharing a generic title are NOT when their
            # bodies differ. Build the snippets from what was actually
            # observed (provider snippet + extractor excerpt), keyed by URL.
            text_by_url = dict(run.source_text)
            for c in run.lineage_claims:
                excerpt = (c.snippet_excerpt or "").strip()
                if c.source_url and excerpt and len(excerpt) > len(
                    text_by_url.get(c.source_url, "")
                ):
                    # Keep the LONGEST observed body for the URL: a short
                    # extracted excerpt must never clobber a longer page
                    # snippet, or copied bodies stop looking like echoes.
                    text_by_url[c.source_url] = excerpt
            echo_items = [
                {**row, "snippet": text_by_url.get(row.get("url") or "", "")}
                for row in run.sources_visited
            ]
            clusters = decision_engine.detect_echo_urls(echo_items)
            run.echo_clusters = clusters
            echo_urls = decision_engine.echo_url_set(clusters)
            run.echo_urls = sorted(echo_urls)
            for row in run.sources_visited:
                if row.get("url") in echo_urls:
                    row["echo_flag"] = True

            decision_engine.evaluate_claims(
                run.lineage_claims,
                sources=run.sources_visited,
                echo_urls=echo_urls,
            )

            triage = decision_engine.triage_sources(
                echo_items, subject=run.query
            )
            by_url = {t.get("url"): t for t in triage if t.get("url")}
            for row in run.sources_visited:
                verdict = by_url.get(row.get("url"))
                if not verdict:
                    continue
                row["triage"] = {
                    "keep": verdict["keep"],
                    "score": verdict["score"],
                    "reason": verdict["reason"],
                    "decision_model": verdict["decision_model"],
                }
        except Exception:  # noqa: BLE001 — advisory only, never fatal
            logger.debug("System One annotation failed", exc_info=True)

    def run(self, query: str) -> ResearchRun:
        from .provider_cache import counters as cache_counters

        run = ResearchRun(
            query=query,
            run_id=str(uuid.uuid4()),
            started_at=int(time.time()),
            providers_used=[p.name for p in self.providers],
        )
        persisted = False
        # Zero baseline so a cache-init failure cannot skip the ledger write.
        before_cache: Dict[str, int] = {
            "hits": 0, "misses": 0, "stores": 0, "entries": 0,
        }
        try:
            try:
                before_cache = cache_counters()
            except Exception:
                logger.debug(
                    "provider cache counters unavailable at run start",
                    exc_info=True,
                )
            raw_dir = self.ledger_path.parent / "raw" / run.run_id
            raw_dir.mkdir(parents=True, exist_ok=True)
            run.raw_dir = str(raw_dir)

            self._research(query, depth=0, run=run)

            # System One advisory pass — echo clusters, claim grades, and
            # source triage. Purely annotative: it never removes a source,
            # never gates a write, and never reaches the tier rules below.
            self._annotate_system_one(run)

            # Build consensus + disagreement map.
            cons = consensus_for(run.lineage_claims)
            run.consensus = {
                f"{a} × {b}": entry for (a, b), entry in cons.items()
            }
            run.disagreements = self._find_disagreements(run.lineage_claims)
            run.lineage_graph = self._build_graph(query, run.lineage_claims, run.strain_meta)

            # Backend tier authority: stamp each claim with the tier the
            # KB's own rules imply, so the frontend never re-derives tiers
            # client-side. Never VERIFIED (human-only). Counts are
            # child-scoped independent domains — see _tuple_domain_counts.
            claim_counts = _tuple_domain_counts(run.lineage_claims)
            for c in run.lineage_claims:
                c.tier = claim_tier(
                    c.child, c.parent_a, c.parent_b,
                    run.disagreements, claim_counts.get(_claim_tuple_key(c), 0),
                )

            # Compute stages — honest mapping of what just happened.
            domains = {
                s.get("engine", "unknown")
                for s in run.sources_visited
            }
            run.stages = [
                {
                    "agent": "hunter",
                    "label": "Hunter",
                    "status": "completed",
                    "summary": f"Discovered {len(run.sources_visited)} sources across {len(domains)} engines",
                    "details": run.sources_visited[:5],
                },
                {
                    "agent": "connector",
                    "label": "Connector",
                    "status": "completed",
                    "summary": f"Linked {len(run.lineage_claims)} lineage edges",
                    "details": [
                        f"{c.child} ← {c.parent_a} × {c.parent_b}"
                        for c in run.lineage_claims[:8]
                    ],
                },
                {
                    "agent": "verifier",
                    "label": "Verifier",
                    "status": "completed",
                    "summary": (
                        f"Consensus: {len(run.consensus)} tuples, "
                        f"{len(run.disagreements)} disagreements"
                    ),
                    "details": [],
                },
            ]

            # Persist to JSONL ledger. SPEC §8.2: every submitted run
            # appends — failures included — so the audit trace has no
            # blind spots. Stamp is best-effort: the cache is disposable
            # and must never block the ledger write.
            try:
                self._stamp_cache_usage(run, before_cache)
            except Exception:
                logger.debug("cache usage stamp failed", exc_info=True)
            self._persist(run)
            persisted = True
        except Exception as e:
            logger.exception("ResearchOrchestrator failed")
            run.error = str(e)
        finally:
            run.completed_at = int(time.time())
            if not persisted:
                # The happy path already wrote the row; research that blew
                # up mid-flight still gets one (with its error attached).
                try:
                    self._stamp_cache_usage(run, before_cache)
                except Exception:
                    logger.debug("cache usage stamp failed", exc_info=True)
                try:
                    self._persist(run)
                except Exception:
                    logger.exception(
                        "Ledger persist failed for run %s", run.run_id
                    )
        return run

    # ------------------------------------------------------------------
    # Claim ingestion: canonicalize names, drop junk children, dedupe
    # ------------------------------------------------------------------
    @staticmethod
    def _ingest_claims(
        run: "ResearchRun",
        query: str,
        claims: List[LineageClaim],
        seen_tuples: Set[Tuple[str, frozenset, str]],
    ) -> None:
        for c in claims:
            c.child = canonical_strain_name(c.child)
            c.parent_a = canonical_strain_name(c.parent_a)
            c.parent_b = canonical_strain_name(c.parent_b)
            c.extra_parents = [canonical_strain_name(p) for p in c.extra_parents]
            if c.parent_roles:
                c.parent_roles = {
                    canonical_strain_name(k): v
                    for k, v in c.parent_roles.items()
                    if v in ("female", "male", "parent")
                }
            if is_junk_child_name(c.child, query):
                continue
            parents = [c.parent_a, c.parent_b, *c.extra_parents]
            if any(is_junk_parent_name(p) for p in parents):
                continue
            key = _claim_dedupe_key(c.child, parents, c.source_url)
            if key in seen_tuples:
                continue
            seen_tuples.add(key)
            run.lineage_claims.append(c)

    # ------------------------------------------------------------------
    # Recursion
    # ------------------------------------------------------------------
    def _research(self, query: str, depth: int, run: ResearchRun) -> None:
        if depth > self.max_depth:
            return
        if len(self._nodes_visited) >= self.max_nodes:
            return

        results: List[ProviderResult] = []
        # Known aliases search under the canonical display name so wiki
        # and billed providers share one cache blob with the real strain.
        search_query = canonical_display_name(query)
        # Web search providers get a cannabis-scoped query so their limited
        # slots aren't spent on homonyms ("Grapefruit" the fruit, "AK-47"
        # the rifle). Wikipedia's own search is precise enough — bare query.
        scoped_query = f"{search_query} cannabis strain lineage genetics"
        for provider in self.providers:
            try:
                provider_query = (
                    search_query if provider.name == "wikipedia" else scoped_query
                )
                rs = provider.search(provider_query, limit=self.per_query_limit)
                for r in rs:
                    if r.url and r.url not in self._urls_seen:
                        self._urls_seen.add(r.url)
                        results.append(r)
                        run.sources_visited.append(_source_row(r))
            except Exception as e:
                logger.warning(
                    "Provider %s failed for %s: %s", provider.name, query, e
                )

        # Targeted primary-history sweeps: at the subject query, ask every
        # capable provider for curated breeding-forum / lineage-DB / archive
        # hits, not just whatever the open web ranked first.
        if depth == 0:
            for provider in self.providers:
                extra: List[ProviderResult] = []
                try:
                    if hasattr(provider, "search_forums"):
                        extra.extend(
                            provider.search_forums(
                                search_query, limit=self.per_query_limit
                            )
                        )
                    if hasattr(provider, "search_domains"):
                        extra.extend(
                            provider.search_domains(
                                f"{search_query} lineage genetics parents cross",
                                PRIMARY_HISTORY_DOMAINS,
                                limit=self.per_query_limit,
                            )
                        )
                except Exception as e:
                    logger.warning(
                        "Primary-history sweep failed for %s: %s",
                        provider.name, e,
                    )
                for r in extra:
                    if r.url and r.url not in self._urls_seen:
                        self._urls_seen.add(r.url)
                        results.append(r)
                        run.sources_visited.append(_source_row(r))

            # Archive discovery — defunct forums (Wayback CDX) and the
            # Internet Archive's texts/web collections. Depth-0 only; the
            # providers are env-gated and disabled for offline tests.
            for provider in self.archive_providers:
                try:
                    archive_results = provider.search(
                        search_query, limit=self.per_query_limit
                    )
                except Exception as e:
                    logger.warning(
                        "Archive provider %s failed for %s: %s",
                        provider.name, query, e,
                    )
                    continue
                for r in archive_results:
                    if r.url and r.url not in self._urls_seen:
                        self._urls_seen.add(r.url)
                        results.append(r)
                        run.sources_visited.append(_source_row(r))

        # Full-page enrichment: snippet-less citations, lineage DBs, forum
        # threads, and thin snippets get a real body before the cannabis
        # gate, so the extractor sees the page instead of a teaser.
        # Depth-0 only, bounded, and cleanly patchable via
        # page_fetcher.fetch_and_extract.
        if depth == 0 and self.enrich_pages and page_fetcher.page_fetch_enabled():
            for r in _enrichment_candidates(results)[:MAX_PAGE_FETCHES]:
                extracted = page_fetcher.fetch_and_extract(r.url)
                if not extracted:
                    continue
                text = (extracted.get("text") or "").strip()
                if not text:
                    continue
                if not (r.snippet or "").strip() or len(text) > len(r.snippet):
                    r.snippet = text[:3000]
                title = (extracted.get("title") or "").strip()
                if title and (
                    not r.title
                    or r.title.lower().startswith(
                        ("perplexity citation", "tavily answer")
                    )
                ):
                    r.title = title
                if not r.source_kind:
                    r.source_kind = extracted.get("source_kind")
                if not r.author_handle:
                    r.author_handle = extracted.get("author_handle")
                if not r.published_at:
                    r.published_at = extracted.get("published_at")
                for row in run.sources_visited:
                    if row.get("url") != r.url:
                        continue
                    if title:
                        row["title"] = r.title
                    if r.source_kind:
                        row["source_kind"] = r.source_kind
                    if r.author_handle:
                        row["author_handle"] = r.author_handle
                    if r.published_at:
                        row["published_at"] = r.published_at
                    break

        # Drop off-topic hits (e.g. citrus pages for a parent named 'Grapefruit').
        # Subject query keeps a fallback hit; recursed parents filter strictly.
        results = self._filter_cannabis_results(results, is_subject=depth == 0)

        # Persist raw responses.
        if run.raw_dir:
            for r in results:
                path = Path(run.raw_dir) / f"{uuid.uuid4().hex[:12]}.json"
                try:
                    path.write_text(
                        json.dumps(r.to_dict(), ensure_ascii=False, indent=2)
                    )
                except OSError:
                    pass

        # ── Content gate: only pages whose text is actually about cannabis
        #    reach extraction. The title/snippet filter above still lets
        #    generic pages through via the subject fallback (kept so obscure
        #    strains still yield a page); letting them into the
        #    regex patterns produced parents like "together plants" from a
        #    Royal Society crop-breeding article queried as "GMO". Raw
        #    copies stay persisted above for chain-of-custody. ────────────
        gated = [
            r
            for r in results
            if _looks_strongly_cannabis(r.title or "", r.snippet or "")
        ]
        if len(gated) != len(results):
            logger.info(
                "content gate: %d/%d results cannabis-relevant for %r",
                len(gated), len(results), query,
            )
        results = gated

        # ── Hybrid extraction: LLM first, regex complement ─────────────
        result_dicts = [r.to_dict() for r in results]
        # Text actually observed per URL — the echo detector's input (see
        # _annotate_system_one). Deliberately off the serialized payload.
        for d in result_dicts:
            url = (d.get("url") or "").strip()
            if url:
                run.source_text[url] = (d.get("snippet") or "").strip()
        llm_done = False
        seen_tuples: Set[Tuple[str, frozenset, str]] = set()
        for c in run.lineage_claims:
            seen_tuples.add(
                _claim_dedupe_key(
                    c.child, [c.parent_a, c.parent_b, *c.extra_parents], c.source_url
                )
            )

        if llm_configured():
            llm_out = extract_with_llm(query, result_dicts)
            if llm_out is not None:
                # Spend first: every LLM pass costs tokens whether or not it
                # yielded usable rows, so accrue before anything can skip it.
                self._accrue_llm_usage(run, llm_out)
            if llm_out and llm_out.used:
                llm_claims: List[LineageClaim] = []
                for row in llm_out.lineage:
                    parents = [canonical_strain_name(p) for p in row["parents"]]
                    llm_claims.append(
                        LineageClaim(
                            child=canonical_strain_name(row["child"]),
                            parent_a=parents[0] if len(parents) > 0 else "",
                            parent_b=parents[1] if len(parents) > 1 else "",
                            extra_parents=list(parents[2:]),
                            source_url=row["source_url"],
                            source_title=row["source_title"],
                            source_engine=row["source_engine"],
                            snippet_excerpt=row["snippet_excerpt"],
                            confidence=row["confidence"],
                            parent_roles=row.get("parent_roles") or {},
                        )
                    )
                self._ingest_claims(run, query, llm_claims, seen_tuples)
                # Collect metadata for the subject strain.
                if llm_out.metadata:
                    slug = normalize_slug(query)
                    # image_url is not metadata. A search hit's hero image is
                    # the lead picture of whichever page matched the name.
                    run.strain_meta[slug] = {
                        k: v
                        for k, v in llm_out.metadata.items()
                        if k in ("summary", "strain_type", "thc_range", "breeder")
                    }
                llm_done = True
                logger.info(
                    "LLM extractor: %d claims for %r (%s)",
                    len(llm_out.lineage), query, llm_out.model,
                )

        # Regex fallback / complement — still valuable for patterns the
        # LLM missed, and always runs when no key is configured.
        llm_urls = {
            c["source_url"]
            for c in (llm_out.lineage if llm_out and llm_out.used else [])
        } if llm_done else set()

        for r in results:
            if r.url and llm_done and r.url in llm_urls:
                # Don't double-extract from a source the LLM already mined.
                continue
            claims = extract_lineage(query, r.to_dict())
            self._ingest_claims(run, query, claims, seen_tuples)

        # Wikipedia full-article deep dive.
        cannabis_hints = (
            "cannabis", "marijuana", "hemp", "strain", "kush", "haze",
            "indica", "sativa", "hybrid", "thc", "cbd",
        )
        query_norm = query.lower().strip()
        query_tokens = set(query_norm.split())

        def _score(r: ProviderResult) -> int:
            title_l = r.title.lower()
            snippet_l = r.snippet.lower()
            score = 0
            for h in cannabis_hints:
                if h in title_l:
                    score += 3
                elif h in snippet_l:
                    score += 1
            if "(cannabis" in title_l or "(cannabis" in snippet_l:
                score += 25
            if "disambiguation" in title_l or "may refer to" in snippet_l[:200]:
                score -= 30
            for t in query_tokens:
                if t and t in title_l:
                    score += 5
                elif t and t in snippet_l:
                    score += 1
            negatives = (
                "film", "movie", "song", "album", "tv", "drama",
                "cruise ship", "video game", "rapper", "music",
                "spider", "venom", "spider-man",
            )
            for n in negatives:
                if n in title_l or n in snippet_l[:300]:
                    score -= 8
            return score

        candidates = [
            r
            for r in results
            if r.source.startswith("wikipedia") and "wiki/" in r.url
        ]
        candidates.sort(key=_score, reverse=True)

        for r in candidates:
            if _score(r) <= 0:
                continue
            title = r.url.split("/wiki/")[-1].replace("_", " ")
            full_text = fetch_wikipedia_full(title)
            if full_text:
                fake_result: Dict[str, Any] = {
                    "title": r.title,
                    "url": r.url,
                    "snippet": full_text[:8000],
                    "source": "wikipedia-full",
                }
                extra = extract_lineage(query, fake_result)
                self._ingest_claims(run, query, extra, seen_tuples)
                run.sources_visited.append({
                    "title": f"{r.title} (full article)",
                    "url": r.url,
                    "engine": "wikipedia-full",
                    "source_kind": "wiki",
                })
                break  # one full fetch per query

        # Follow-up targeted lineage query if first pass found zero parents.
        parents_found = {c.parent_a.lower() for c in run.lineage_claims}
        parents_found.update(c.parent_b.lower() for c in run.lineage_claims)
        if not parents_found and depth == 0:
            targeted = f"{search_query} parents lineage genetics cross"
            fallback_results: List[ProviderResult] = []
            for provider in self.providers:
                try:
                    provider_query = (
                        targeted
                        if provider.name == "wikipedia"
                        else f"{targeted} cannabis strain"
                    )
                    rs = provider.search(
                        provider_query, limit=self.per_query_limit
                    )
                    for r in rs:
                        if (
                            r.url
                            and r.url not in self._urls_seen
                            and _looks_strongly_cannabis(r.title or "", r.snippet or "")
                        ):
                            self._urls_seen.add(r.url)
                            fallback_results.append(r)
                            run.sources_visited.append(_source_row(r))
                except Exception:
                    pass

            # Raw evidence for the fallback pass is persisted too (same
            # chain-of-custody as the first pass) before extraction.
            if run.raw_dir:
                for r in fallback_results:
                    path = Path(run.raw_dir) / f"{uuid.uuid4().hex[:12]}.json"
                    try:
                        path.write_text(
                            json.dumps(r.to_dict(), ensure_ascii=False, indent=2)
                        )
                    except OSError:
                        pass

            # LLM first (it reads the whole fallback set), regex complement
            # for any URL the LLM did not mine.
            fallback_llm_urls: Set[str] = set()
            if fallback_results and llm_configured():
                fb_out = extract_with_llm(
                    query, [r.to_dict() for r in fallback_results]
                )
                if fb_out is not None:
                    self._accrue_llm_usage(run, fb_out)
                if fb_out and fb_out.used:
                    fb_claims: List[LineageClaim] = []
                    for row in fb_out.lineage:
                        parents = [
                            canonical_strain_name(p) for p in row["parents"]
                        ]
                        fb_claims.append(
                            LineageClaim(
                                child=canonical_strain_name(row["child"]),
                                parent_a=parents[0] if len(parents) > 0 else "",
                                parent_b=parents[1] if len(parents) > 1 else "",
                                extra_parents=list(parents[2:]),
                                source_url=row["source_url"],
                                source_title=row["source_title"],
                                source_engine=row["source_engine"],
                                snippet_excerpt=row["snippet_excerpt"],
                                confidence=row["confidence"],
                                parent_roles=row.get("parent_roles") or {},
                            )
                        )
                    self._ingest_claims(run, query, fb_claims, seen_tuples)
                    fallback_llm_urls = {
                        r["source_url"] for r in fb_out.lineage
                    }

            for r in fallback_results:
                if r.url and r.url in fallback_llm_urls:
                    continue
                claims = extract_lineage(query, r.to_dict())
                self._ingest_claims(run, query, claims, seen_tuples)

        # Recurse into discovered parents.
        #
        # Deterministic hygiene only: an extracted "parent" that is a
        # lineage-sentence word ("cross", "genetics", …) is dropped — that
        # is the extractor's own contract, not a model judgement. System One
        # may then ORDER the queue by advisory signal, but it must NEVER
        # veto a real parent: skipping one would stop it from being
        # researched and materialized, silently changing edges and tiers.
        # Deterministic recursion order: parents in the order the extractor
        # discovered them, de-duplicated, junk names dropped. System One
        # advisory scores must NEVER reorder or veto recursion, because DFS
        # shares the global max_nodes budget and reordering could crowd out
        # a real parent and alter materialized nodes/tiers (SPEC §3.3).
        candidates: List[str] = []
        seen_parents: Set[str] = set()
        for c in run.lineage_claims:
            for p in (c.parent_a, c.parent_b, *c.extra_parents):
                pl = p.lower()
                if (
                    not p
                    or pl in seen_parents
                    or pl in self._nodes_visited
                    or pl == query.lower()
                ):
                    continue
                seen_parents.add(pl)
                if not is_junk_parent_name(p):
                    candidates.append(p)

        budget = max(0, self.max_nodes - len(self._nodes_visited))
        for parent in candidates[:budget]:
            if len(self._nodes_visited) >= self.max_nodes:
                break
            self._nodes_visited.add(parent.lower())
            self._research(parent, depth=depth + 1, run=run)

    # ------------------------------------------------------------------
    # LLM spend accounting
    # ------------------------------------------------------------------
    @staticmethod
    def _accrue_llm_usage(run: "ResearchRun", out: Any) -> None:
        """Fold one extraction pass's provider usage block into the run's
        running totals. Runs even when the pass produced nothing usable —
        tokens were spent either way."""
        usage = getattr(out, "usage", None) or {}
        if not isinstance(usage, dict) or not usage:
            return
        agg = run.llm_usage
        agg["calls"] = agg.get("calls", 0) + 1
        model = getattr(out, "model", "")
        if model:
            agg["model"] = model
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if isinstance(value, (int, float)):
                agg[key] = agg.get(key, 0) + int(value)

    # ------------------------------------------------------------------
    # Disagreement detection
    # ------------------------------------------------------------------
    def _find_disagreements(
        self, claims: List[LineageClaim]
    ) -> List[Dict[str, Any]]:
        by_child: Dict[str, List[LineageClaim]] = {}
        for c in claims:
            by_child.setdefault(c.child.lower(), []).append(c)

        disagreements: List[Dict[str, Any]] = []
        for child, clist in by_child.items():
            # An assertion = the parent-SET one source URL gives the child.
            urls_by_tuple: Dict[frozenset, Set[str]] = {}
            for c in clist:
                pt = frozenset(
                    p for p in (c.parent_a, c.parent_b, *c.extra_parents) if p
                )
                if not pt:
                    continue
                urls_by_tuple.setdefault(pt, set()).add(c.source_url or "")
            tuples = set(urls_by_tuple)
            # Same rule as the KB's recompute(): two assertions conflict
            # only when neither set equals nor contains the other — a
            # subset is a partial telling of the same story, not a
            # contradiction.
            if not any_parent_sets_conflict(tuples):
                continue
            disagreements.append({
                "child": child,
                "tuples": [
                    {
                        "parents": sorted(t),
                        "sources": len(
                            {u for u in urls_by_tuple[t] if u}
                        ),
                    }
                    for t in sorted(urls_by_tuple, key=sorted)
                ],
                "summary": (
                    f"{child} has {len(tuples)} conflicting parent-strain "
                    "assertions"
                ),
            })
        return disagreements

    # ------------------------------------------------------------------
    # Graph construction
    # ------------------------------------------------------------------
    def _build_graph(
        self, query: str, claims: List[LineageClaim], strain_meta: Dict[str, Dict[str, Any]]
    ) -> Dict[str, Any]:
        nodes_by_id: Dict[str, Dict[str, Any]] = {}
        edges_by_id: Dict[str, Dict[str, Any]] = {}

        root_slug = normalize_slug(query)
        root_meta = strain_meta.get(root_slug, {})
        nodes_by_id[root_slug] = {
            "id": root_slug,
            "type": "Strain",
            "data": {
                "name": query,
                "slug": root_slug,
                "is_root": True,
                "summary": root_meta.get("summary"),
            },
        }

        # Group claims by (child, parent_tuple).
        groups: Dict[Tuple[str, Tuple[str, ...]], List[LineageClaim]] = {}
        for c in claims:
            pt = tuple([p for p in (c.parent_a, c.parent_b, *c.extra_parents) if p])
            if not pt:
                continue
            groups.setdefault((c.child.lower(), pt), []).append(c)

        # Detect disagreements for coloring (parent-SETs, same rule as the
        # KB: neither equal nor subset).
        child_to_tuples: Dict[str, Set[frozenset]] = {}
        for (child, pt), _ in groups.items():
            child_to_tuples.setdefault(child, set()).add(frozenset(pt))

        for (child, pt), clist in groups.items():
            # Ensure strain nodes exist for child + every parent.
            for name in [child, *pt]:
                nid = normalize_slug(name)
                if nid not in nodes_by_id:
                    meta = strain_meta.get(nid, {})
                    nodes_by_id[nid] = {
                        "id": nid,
                        "type": "Strain",
                        "data": {
                            "name": name,
                            "slug": nid,
                            "summary": meta.get("summary"),
                        },
                    }

            avg_conf = sum(c.confidence for c in clist) / len(clist)
            unique_urls = list({c.source_url for c in clist if c.source_url})

            # Coloring. Same rules as the KB's recompute(): conflict via
            # parent-SET comparison; consensus counts independent domains
            # (never URLs, never provider-synthesized answers).
            siblings = child_to_tuples.get(child, set())
            if any_parent_sets_conflict(siblings):
                color = "red"
                agreement = "disagreement"
            elif len(independent_domains(unique_urls)) >= 2:
                color = "green"
                agreement = "multi_source"
            else:
                color = "amber"
                agreement = "single_source"

            # Edges: child → each parent.
            for parent_name in pt:
                parent_slug = normalize_slug(parent_name)
                eid = f"e::{normalize_slug(child)}::{parent_slug}"
                edges_by_id[eid] = {
                    "id": eid,
                    "source": normalize_slug(child),
                    "target": parent_slug,
                    "data": {
                        "color": color,
                        "agreement": agreement,
                        "source_count": len(unique_urls),
                        "sources": unique_urls[:5],
                        "avg_confidence": round(avg_conf, 3),
                        "other_parents": [p for p in pt if p != parent_name],
                    },
                    "label": " × ".join(pt) if parent_name == pt[0] else "",
                }

        return {
            "nodes": list(nodes_by_id.values()),
            "edges": list(edges_by_id.values()),
            "node_count": len(nodes_by_id),
            "edge_count": len(edges_by_id),
        }

    # ------------------------------------------------------------------
    # Persistence (JSONL ledger only — KB merge is done by the API route)
    # ------------------------------------------------------------------
    def _persist(self, run: ResearchRun) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as f:
            summary = {
                "kind": "research_run",
                "run_id": run.run_id,
                "query": run.query,
                "started_at": run.started_at,
                "completed_at": run.completed_at,
                "providers_used": run.providers_used,
                "sources_count": len(run.sources_visited),
                "lineage_claims_count": len(run.lineage_claims),
                "disagreement_count": len(run.disagreements),
                "node_count": run.lineage_graph.get("node_count", 0),
                "edge_count": run.lineage_graph.get("edge_count", 0),
                # Honest failure + spend: written for every run, successful
                # or not (see run()'s finally block).
                "error": run.error,
                "llm_usage": run.llm_usage or None,
                "cache_usage": run.cache_usage or None,
            }
            f.write(json.dumps(summary, ensure_ascii=False) + "\n")
            for c in run.lineage_claims:
                row = {
                    "kind": "lineage_claim",
                    "run_id": run.run_id,
                    "query": run.query,
                    "claim": c.to_dict(),
                    "ingested_at": int(time.time()),
                }
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
