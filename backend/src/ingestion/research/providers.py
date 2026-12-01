"""Provider abstractions for Tavily, SearXNG, Perplexity, DuckDuckGo, and Wikipedia.

All providers implement ``ProviderResult`` shape:
    {"title": str, "url": str, "snippet": str, "source": str,
     "score": float | None, "image_url": str | None}

``image_url`` stays on the dataclass so older cache rows still parse.
Providers do not populate it: a page's lead image is not a photo of the
strain, and the graph does not render one.

Activation:
  - TAVILY_API_KEY present       → TavilyProvider (live, billed, free trial)
  - SEARXNG_URL present          → SearXNGProvider (self-hosted metasearch)
  - PERPLEXITY_API_KEY present   → PerplexityProvider (live, billed, free trial)
  - DuckDuckGo                   → (always on, free HTML search, no key)
  - Wikipedia                    → (always on, free, summary + full-article)

All providers have a 10–45s timeout and gracefully degrade to an empty list
on network errors so one provider's failure doesn't sink the whole research
run.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence
import logging
import re
from urllib.parse import unquote, urlsplit

import httpx
import time

from .provider_cache import cached_payload

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Curated cannabis primary-history domains.
#
# Breeding forums and archives — not seed shops — are where lineage is
# discussed and corroborated. Targeted ``site:`` sweeps over these keep
# search slots (and billed tokens) off generic non-cannabis noise.
# ---------------------------------------------------------------------------
CANNABIS_FORUM_DOMAINS: tuple = (
    "icmag.com", "overgrow.com", "thcfarmer.com", "rollitup.org",
    "uk420.com", "mrnice.nl", "breedbay.co.uk", "beanbasement.nl",
    "phenohunter.org", "420magazine.com", "opengrow.com",
)
CANNABIS_LINEAGE_DB_DOMAINS: tuple = ("seedfinder.eu",)
CANNABIS_ARCHIVE_DOMAINS: tuple = ("web.archive.org", "archive.org")
PRIMARY_HISTORY_DOMAINS: tuple = (
    CANNABIS_FORUM_DOMAINS
    + CANNABIS_LINEAGE_DB_DOMAINS
    + CANNABIS_ARCHIVE_DOMAINS
)

# Two site-sweep batches (SearXNG query length limits make one big OR fragile).
_SEARXNG_FORUM_BATCHES: tuple = (
    ("icmag.com", "overgrow.com", "thcfarmer.com", "mrnice.nl", "seedfinder.eu"),
    (
        "rollitup.org", "uk420.com", "breedbay.co.uk", "beanbasement.nl",
        "phenohunter.org", "420magazine.com", "archive.org",
    ),
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class ProviderResult:
    title: str
    url: str
    snippet: str
    source: str
    score: Optional[float] = None
    image_url: Optional[str] = None
    # Provenance surfaced by the archive providers and the page fetcher.
    source_kind: Optional[str] = None
    author_handle: Optional[str] = None
    published_at: Optional[str] = None
    wayback_url: Optional[str] = None
    archived_at: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "source": self.source,
            "score": self.score,
            "image_url": self.image_url,
            "source_kind": self.source_kind,
            "author_handle": self.author_handle,
            "published_at": self.published_at,
            "wayback_url": self.wayback_url,
            "archived_at": self.archived_at,
        }


class ResearchProvider(Protocol):
    name: str

    def search(self, query: str, limit: int = 10) -> List[ProviderResult]: ...


def _results_from_payload(
    payload: Any, default_source: str = ""
) -> List[ProviderResult]:
    """Rebuild ``ProviderResult`` rows from a cached JSON payload."""
    if not payload:
        return []
    out: List[ProviderResult] = []
    for d in payload:
        if not isinstance(d, dict):
            continue
        out.append(
            ProviderResult(
                title=d.get("title") or "",
                url=d.get("url") or "",
                snippet=d.get("snippet") or "",
                source=d.get("source") or default_source,
                score=d.get("score"),
                image_url=d.get("image_url"),
                source_kind=d.get("source_kind"),
                author_handle=d.get("author_handle"),
                published_at=d.get("published_at"),
                wayback_url=d.get("wayback_url"),
                archived_at=d.get("archived_at"),
            )
        )
    return out


def _clean_excerpt(text: str, max_chars: int = 3000) -> str:
    """Strip tags and collapse whitespace for a raw-content excerpt."""
    cleaned = _HTML_TAG_RE.sub(" ", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_chars]


def cached_search(
    search_fn: Callable[..., List[ProviderResult]],
) -> Callable[..., List[ProviderResult]]:
    """Skip HTTP on a TTL hit. Empty live results are not stored.

    Backwards-compatible cache-key extension point: a provider may define an
    optional ``cache_key_extra() -> str`` method whose return value is folded
    into the key. That lets a provider distinguish configs that change the
    actual request (e.g. a SearXNG base URL or engine list) without every
    other provider growing the hook.
    """

    @wraps(search_fn)
    def wrapped(self: Any, query: str, limit: int = 10) -> List[ProviderResult]:
        def fetch() -> List[Dict[str, Any]]:
            rows = search_fn(self, query, limit=limit)
            return [r.to_dict() for r in rows]

        extra_parts = [str(limit)]
        hook = getattr(self, "cache_key_extra", None)
        if callable(hook):
            try:
                hook_value = hook() or ""
            except Exception:
                hook_value = ""
            if hook_value:
                extra_parts.append(str(hook_value))

        payload = cached_payload(
            provider=getattr(self, "name", "unknown"),
            kind="search",
            query=query,
            extra="|".join(extra_parts),
            fetch=fetch,
        )
        return _results_from_payload(payload, getattr(self, "name", ""))

    return wrapped


# ---------------------------------------------------------------------------
# Tavily — billed, breadth-first web search (Bearer header)
# ---------------------------------------------------------------------------

class TavilyProvider:
    name = "tavily"

    def __init__(self, api_key: str, timeout: float = 15.0) -> None:
        self.api_key = api_key
        self.timeout = timeout

    @cached_search
    def search(self, query: str, limit: int = 10) -> List[ProviderResult]:
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(
                    "https://api.tavily.com/search",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={
                        "query": query,
                        "max_results": min(limit, 20),
                        "include_answer": True,
                        "search_depth": "advanced",
                    },
                )
                if resp.status_code != 200:
                    logger.warning("Tavily returned HTTP %s", resp.status_code)
                    return []
                data = resp.json()
        except Exception as e:
            logger.warning("Tavily network error: %s", e)
            return []

        results: List[ProviderResult] = []
        for r in data.get("results", []) or []:
            results.append(
                ProviderResult(
                    title=r.get("title", ""),
                    url=r.get("url", ""),
                    snippet=r.get("content", ""),
                    source=self.name,
                    score=r.get("score"),
                )
            )
        # Synthesized answer as a standalone result.
        answer = data.get("answer")
        if answer:
            results.insert(
                0,
                ProviderResult(
                    title=f"Tavily answer: {query}",
                    url=f"tavily://answer/{query.replace(' ', '_')}",
                    snippet=answer,
                    source=f"{self.name}-answer",
                    score=None,
                ),
            )
        return results

    def search_domains(
        self,
        query: str,
        domains: Sequence[str],
        limit: int = 8,
        include_raw_content: bool = True,
    ) -> List[ProviderResult]:
        """Targeted search restricted to ``domains`` (``include_domains``).

        Cached under ``kind='search_domains'``. When a result carries
        ``raw_content`` richer than its ``content``, a cleaned excerpt (up
        to 3000 chars) becomes the snippet so the extractor sees the page
        body, not the one-line teaser.
        """
        domain_list = [d for d in domains if d]

        def fetch() -> List[Dict[str, Any]]:
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    resp = client.post(
                        "https://api.tavily.com/search",
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        json={
                            "query": query,
                            "max_results": min(limit, 20),
                            "include_domains": domain_list,
                            "include_raw_content": include_raw_content,
                            "include_answer": False,
                            "search_depth": "advanced",
                        },
                    )
                    if resp.status_code != 200:
                        logger.warning("Tavily returned HTTP %s", resp.status_code)
                        return []
                    data = resp.json()
            except Exception as e:
                logger.warning("Tavily network error: %s", e)
                return []

            out: List[ProviderResult] = []
            for r in data.get("results", []) or []:
                content = r.get("content", "") or ""
                raw = r.get("raw_content") or ""
                snippet = _clean_excerpt(raw) if (raw and len(raw) > len(content)) else content
                out.append(
                    ProviderResult(
                        title=r.get("title", ""),
                        url=r.get("url", ""),
                        snippet=snippet,
                        source=self.name,
                        score=r.get("score"),
                    )
                )
            return [r.to_dict() for r in out]

        payload = cached_payload(
            provider=self.name,
            kind="search_domains",
            query=query,
            extra=(
                f"{limit}|{bool(include_raw_content)}|"
                f"{','.join(sorted(domain_list))}"
            ),
            fetch=fetch,
        )
        return _results_from_payload(payload, self.name)


# ---------------------------------------------------------------------------
# SearXNG — self-hosted metasearch (JSON API, no key required)
# ---------------------------------------------------------------------------

# Transient circuit breaker for SearXNG (keyed by normalized base URL) so an
# unreachable self-hosted/Tailscale instance fails fast after one timeout
# instead of adding N × SEARXNG_TIMEOUT seconds to a recursive run.
_SEARXNG_TRANSIENT_COOLDOWN_S = 60
_searxng_block_until: Dict[str, float] = {}


def _searxng_is_disabled(norm_url: str) -> bool:
    return time.monotonic() < _searxng_block_until.get(norm_url, 0.0)


class SearXNGProvider:
    name = "searxng"

    def __init__(
        self,
        base_url: str,
        timeout: float = 15.0,
        engines: str = "",
        auth_header: str = "",
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.timeout = timeout
        self.engines = (engines or "").strip()
        self.auth_header = (auth_header or "").strip()

    def _normalized_base_url(self) -> str:
        """Scheme+netloc+path, credentials/query/fragment stripped.

        Two providers pointed at the same host-path but different credentials
        or query strings share a cache blob; a different path does not.
        """
        raw = (self.base_url or "").strip()
        try:
            parts = urlsplit(raw)
        except ValueError:
            return raw.rstrip("/")
        if not parts.scheme and not parts.netloc:
            return raw.rstrip("/")
        try:
            port = parts.port
        except ValueError:
            port = None
        netloc = parts.hostname or ""
        if port:
            netloc = f"{netloc}:{port}"
        return f"{parts.scheme}://{netloc}{parts.path.rstrip('/')}"

    def cache_key_extra(self) -> str:
        """Config that changes the request: base URL + sorted engines.

        Folded into the provider cache key so switching SEARXNG_URL or
        SEARXNG_ENGINES never returns another instance's results.
        """
        engines = ",".join(
            sorted(e.strip() for e in (self.engines or "").split(",") if e.strip())
        )
        return f"{self._normalized_base_url()}|{engines}"

    def _headers(self) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        auth = self.auth_header
        if not auth:
            return headers
        if auth.lower().startswith("bearer "):
            headers["Authorization"] = auth
        elif ":" in auth:
            key, _, value = auth.partition(":")
            if key.strip():
                headers[key.strip()] = value.strip()
        else:
            headers["Authorization"] = f"Bearer {auth}"
        return headers

    def _fetch(self, query: str, limit: int) -> List[ProviderResult]:
        norm = self._normalized_base_url()
        if _searxng_is_disabled(norm):
            return []
        params: Dict[str, Any] = {
            "q": query,
            "format": "json",
            "categories": "general",
        }
        if self.engines:
            params["engines"] = self.engines
        try:
            with httpx.Client(
                timeout=self.timeout, headers=self._headers()
            ) as client:
                resp = client.get(f"{self.base_url}/search", params=params)
                if resp.status_code != 200:
                    if resp.status_code >= 500:
                        _searxng_block_until[norm] = (
                            time.monotonic() + _SEARXNG_TRANSIENT_COOLDOWN_S
                        )
                    logger.warning("SearXNG returned HTTP %s", resp.status_code)
                    return []
                data = resp.json()
        except Exception as e:
            _searxng_block_until[norm] = (
                time.monotonic() + _SEARXNG_TRANSIENT_COOLDOWN_S
            )
            logger.warning("SearXNG network error: %s", e)
            return []

        results: List[ProviderResult] = []
        for r in (data.get("results") or [])[:limit]:
            if not isinstance(r, dict):
                continue
            url = r.get("url") or ""
            if not url:
                continue
            results.append(
                ProviderResult(
                    title=r.get("title") or "",
                    url=url,
                    snippet=r.get("content") or r.get("snippet") or "",
                    source=self.name,
                    score=r.get("score"),
                )
            )
        return results

    @cached_search
    def search(self, query: str, limit: int = 10) -> List[ProviderResult]:
        return self._fetch(query, limit)

    def search_forums(self, query: str, limit: int = 8) -> List[ProviderResult]:
        """Two targeted ``site:`` sweeps over curated primary-history domains.

        Cached under ``kind='search_forums'`` and deduped by URL across both
        sweeps so a domain appearing in both batches is one voice.
        """

        def fetch() -> List[Dict[str, Any]]:
            out: List[ProviderResult] = []
            seen: set = set()
            for batch in _SEARXNG_FORUM_BATCHES:
                clauses = " OR ".join(f"site:{d}" for d in batch)
                site_query = f"{query} ({clauses})"
                for r in self._fetch(site_query, limit):
                    if r.url and r.url not in seen:
                        seen.add(r.url)
                        out.append(r)
            return [r.to_dict() for r in out[:limit]]

        payload = cached_payload(
            provider=self.name,
            kind="search_forums",
            query=query,
            extra=f"{limit}|{self.cache_key_extra()}",
            fetch=fetch,
        )
        return _results_from_payload(payload, self.name)


# ---------------------------------------------------------------------------
# Perplexity — chat/completions sonar model (Bearer auth)
# ---------------------------------------------------------------------------

_DEEP_RESEARCH_PROMPT = (
    "You are a cannabis lineage research assistant. For the query below, "
    "search the web and return a detailed, source-anchored analysis of the "
    "strain's parentage (genetic lineage). Report every parent strain named, "
    "with the source URLs that assert each relationship. Note any disagreements "
    "between sources. Also note: strain type (indica/sativa/hybrid), breeder "
    "name if known, THC range if stated, and a one-paragraph factual summary."
)

# Circuit breaker: a rejected key (401/403) will not start working
# mid-run, so stop paying the ~10s timeout on every query. Transient
# failures get a short backoff instead so one blip doesn't kill the
# provider for the rest of the run.
_PPLX_AUTH_COOLDOWN_S = 900
_PPLX_TRANSIENT_COOLDOWN_S = 60
_pplx_auth_block_until = 0.0
_pplx_transient_block_until = 0.0


def perplexity_is_disabled() -> bool:
    """True when the circuit breaker has tripped (auth or transient backoff)."""
    now = time.monotonic()
    return now < _pplx_auth_block_until or now < _pplx_transient_block_until


def note_perplexity_auth_failure() -> None:
    """Trip the auth breaker after a rejected key (401/403)."""
    global _pplx_auth_block_until
    _pplx_auth_block_until = time.monotonic() + _PPLX_AUTH_COOLDOWN_S
    logger.warning(
        "Perplexity auth failed — skipping provider for %ss (check PERPLEXITY_API_KEY)",
        _PPLX_AUTH_COOLDOWN_S,
    )


class PerplexityProvider:
    name = "perplexity"

    def __init__(self, api_key: str, timeout: float = 45.0) -> None:
        self.api_key = api_key
        self.timeout = timeout

    @cached_search
    def search(self, query: str, limit: int = 10) -> List[ProviderResult]:
        global _pplx_transient_block_until
        if perplexity_is_disabled():
            return []
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(
                    "https://api.perplexity.ai/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": "sonar",
                        "messages": [
                            {"role": "system", "content": _DEEP_RESEARCH_PROMPT},
                            {"role": "user", "content": query},
                        ],
                        "temperature": 0,
                    },
                )
                if resp.status_code != 200:
                    if resp.status_code in (401, 403):
                        note_perplexity_auth_failure()
                    else:
                        _pplx_transient_block_until = (
                            time.monotonic() + _PPLX_TRANSIENT_COOLDOWN_S
                        )
                        logger.warning("Perplexity returned HTTP %s", resp.status_code)
                    return []
                data = resp.json()
        except Exception as e:
            _pplx_transient_block_until = time.monotonic() + _PPLX_TRANSIENT_COOLDOWN_S
            logger.warning("Perplexity network error: %s", e)
            return []

        results: List[ProviderResult] = []

        # The model's synthesized answer becomes a rich snippet.
        try:
            content = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError):
            content = ""
        if content:
            results.append(
                ProviderResult(
                    title=f"Perplexity answer: {query}",
                    url=f"perplexity://answer/{query.replace(' ', '_')}",
                    snippet=content,
                    source=f"{self.name}-answer",
                    score=None,
                )
            )

        # Citations become individual results the extractor can parse.
        citations = data.get("citations") or []
        for i, url in enumerate(citations[:limit]):
            results.append(
                ProviderResult(
                    title=f"Perplexity citation {i+1}",
                    url=url,
                    snippet="",
                    source=self.name,
                    score=None,
                )
            )

        return results


# ---------------------------------------------------------------------------
# DuckDuckGo — free HTML endpoint (no key, rate-limited but works)
# ---------------------------------------------------------------------------

_DDG_UA = "CRS-01-Research/1.0 (educational; duckduckgo)"
_DDG_LINK_RE = re.compile(
    r'<a[^>]*\bclass\s*=\s*"[^"]*result__a[^"]*"[^>]*\bhref\s*=\s*"([^"]+)"[^>]*>'
    r'((?:(?!</a>).)*)</a>',
    re.S,
)
_DDG_SNIPPET_RE = re.compile(
    r'<a[^>]*\bclass\s*=\s*"[^"]*result__snippet[^"]*"[^>]*>'
    r'((?:(?!</a>).)*)</a>',
    re.S,
)


def _ddg_strip(t: str) -> str:
    t = re.sub(r"<[^>]+>", "", t)
    t = t.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    t = t.replace("&#39;", "'").replace("&quot;", '"').replace("&nbsp;", " ")
    return re.sub(r"\s+", " ", t).strip()


def _ddg_decode_url(href: str) -> str:
    """DuckDuckGo wraps result URLs in a redirect — extract the real target."""
    m = re.search(r"[?&]uddg=([^&]+)", href)
    if m:
        return unquote(m.group(1))
    return href


class DuckDuckGoProvider:
    name = "duckduckgo"

    def __init__(self, timeout: float = 12.0) -> None:
        self.timeout = timeout

    @cached_search
    def search(self, query: str, limit: int = 10) -> List[ProviderResult]:
        try:
            with httpx.Client(timeout=self.timeout, headers={"User-Agent": _DDG_UA}) as client:
                resp = client.get(
                    "https://html.duckduckgo.com/html/",
                    params={"q": query},
                    follow_redirects=True,
                )
                if resp.status_code != 200:
                    logger.warning("DDG returned HTTP %s", resp.status_code)
                    return []
                html = resp.text
        except Exception as e:
            logger.warning("DDG network error: %s", e)
            return []

        # Parse result blocks: each result__body contains a title link
        # (result__a) and optionally a snippet (result__snippet).
        # We heuristically pair them by scanning the HTML linearly.
        results: List[ProviderResult] = []

        # Split on result__body blocks.
        bodies = re.split(
            r'<[^>]*\bclass\s*=\s*"[^"]*\bresults_links[^"]*"[^>]*>', html
        )
        # The first chunk is the header; the rest are results.
        for block in bodies[1:]:
            if len(results) >= limit:
                break
            a_m = _DDG_LINK_RE.search(block)
            s_m = _DDG_SNIPPET_RE.search(block)
            if not a_m:
                continue
            url = _ddg_decode_url(a_m.group(1))
            title = _ddg_strip(a_m.group(2))
            snippet = _ddg_strip(s_m.group(1)) if s_m else ""
            if not url or not title:
                continue
            results.append(
                ProviderResult(
                    title=title,
                    url=url,
                    snippet=snippet,
                    source=self.name,
                )
            )

        return results


# ---------------------------------------------------------------------------
# Wikipedia — free, full-article + summary fetch
# ---------------------------------------------------------------------------

class WikipediaProvider:
    name = "wikipedia"

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout
        self.ua = "CRS-01-Research/1.0 (educational; contact: testers@crs01.local)"

    def _get_with_retry(
        self, client: httpx.Client, url: str, params: dict = None
    ) -> Optional[httpx.Response]:
        for attempt in range(3):
            try:
                resp = client.get(url, params=params)
                if resp.status_code == 429:
                    wait = float(resp.headers.get("Retry-After", "2"))
                    time.sleep(min(wait, 5))
                    continue
                return resp
            except Exception as e:
                logger.warning("Wikipedia GET error (attempt %s): %s", attempt, e)
                time.sleep(1)
        return None

    @cached_search
    def search(self, query: str, limit: int = 10) -> List[ProviderResult]:
        try:
            with httpx.Client(
                timeout=self.timeout, headers={"User-Agent": self.ua}
            ) as client:
                r1 = self._get_with_retry(
                    client,
                    "https://en.wikipedia.org/w/api.php",
                    params={
                        "action": "opensearch",
                        "format": "json",
                        "search": query,
                        "limit": str(max(limit * 2, 6)),
                        "namespace": "0",
                    },
                )
                if r1 is None:
                    return []
                titles = (r1.json() or [[]])[1] or []

                results: List[ProviderResult] = []
                for title in titles:
                    if len(results) >= limit:
                        break
                    r2 = self._get_with_retry(
                        client,
                        f"https://en.wikipedia.org/api/rest_v1/page/summary/{title.replace(' ', '_')}",
                    )
                    if r2 is None or r2.status_code != 200:
                        continue
                    data = r2.json()
                    extract = (data.get("extract") or "").strip()
                    if not extract:
                        continue
                    page_url = (
                        (data.get("content_urls") or {})
                        .get("desktop", {})
                        .get("page")
                        or f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
                    )
                    # The summary payload's thumbnail/originalimage is the
                    # article's hero image (a map, a person, a logo), not a
                    # photograph of the cultivar. Leave it off the result.
                    results.append(
                        ProviderResult(
                            title=data.get("title") or title,
                            url=page_url,
                            snippet=extract,
                            source=self.name,
                            score=None,
                        )
                    )
                return results
        except Exception as e:
            logger.warning("Wikipedia network error: %s", e)
            return []


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

def get_research_providers() -> List[ResearchProvider]:
    """Return active providers in priority order.

    Order:
      1. Tavily       (if TAVILY_API_KEY set)
      2. SearXNG      (if SEARXNG_URL set)
      3. Perplexity   (if PERPLEXITY_API_KEY set)
      4. DuckDuckGo   (always, free)
      5. Wikipedia    (always, free fallback)
    """
    providers: List[ResearchProvider] = []
    tavily_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if tavily_key:
        providers.append(TavilyProvider(tavily_key))
    searxng_url = os.environ.get("SEARXNG_URL", "").strip()
    if searxng_url:
        try:
            searxng_timeout = float(
                os.environ.get("SEARXNG_TIMEOUT", "15") or "15"
            )
        except (TypeError, ValueError):
            searxng_timeout = 15.0
        providers.append(
            SearXNGProvider(
                searxng_url,
                timeout=searxng_timeout,
                engines=os.environ.get("SEARXNG_ENGINES", ""),
                auth_header=os.environ.get("SEARXNG_AUTH_HEADER", ""),
            )
        )
    pplx_key = os.environ.get("PERPLEXITY_API_KEY", "").strip()
    if pplx_key:
        providers.append(PerplexityProvider(pplx_key))
    providers.append(DuckDuckGoProvider())  # free, no key
    providers.append(WikipediaProvider())   # always-on fallback
    return providers


def get_archive_providers() -> List[ResearchProvider]:
    """Return the archive-discovery providers that are switched on.

    ``wayback-cdx`` (defunct-forum CDX sweeps) and ``internet-archive``
    (texts/web collection search) both default ON in production but are
    disabled by the test suite so offline runs make no network calls.
    Imported lazily to avoid a providers ↔ archive_providers import cycle.
    """
    providers: List[ResearchProvider] = []
    if _env_enabled("CRS_WAYBACK_CDX_ENABLED", True):
        from .archive_providers import WaybackCDXProvider
        providers.append(WaybackCDXProvider())
    if _env_enabled("CRS_INTERNET_ARCHIVE_ENABLED", True):
        from .archive_providers import InternetArchiveProvider
        providers.append(InternetArchiveProvider())
    return providers


def _env_enabled(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")
