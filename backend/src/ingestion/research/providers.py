"""Search providers: SearXNG (self-hosted, forum-aware) + Wikipedia.

All providers return ``ProviderResult`` rows, cache non-empty responses via
the disposable provider cache, and fail open to ``[]`` on network errors.
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Protocol
from urllib.parse import quote, urlsplit

import httpx

from ...graph.agreement import (
    CANNABIS_FORUM_DOMAINS,
    CANNABIS_LINEAGE_DB_DOMAINS,
)
from .provider_cache import cached_payload

logger = logging.getLogger(__name__)

# Two site-sweep batches (SearXNG query length limits make one big OR fragile).
_SEARXNG_FORUM_BATCHES: tuple = (
    ("icmag.com", "overgrow.com", "thcfarmer.com", "mrnice.nl", "seedfinder.eu"),
    (
        "rollitup.org", "uk420.com", "breedbay.co.uk", "beanbasement.nl",
        "phenohunter.org", "420magazine.com", "archive.org",
    ),
)

_WIKI_UA = "CRS-01-Research/1.0 (educational; contact: testers@crs01.local)"


@dataclass
class ProviderResult:
    title: str
    url: str
    snippet: str
    source: str
    score: Optional[float] = None
    image_url: Optional[str] = None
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


def cached_search(
    search_fn: Callable[..., List[ProviderResult]],
) -> Callable[..., List[ProviderResult]]:
    """Skip HTTP on a TTL hit. Empty live results are not stored."""

    @wraps(search_fn)
    def wrapped(self: Any, query: str, limit: int = 10) -> List[ProviderResult]:
        def fetch() -> List[Dict[str, Any]]:
            return [r.to_dict() for r in search_fn(self, query, limit=limit)]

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
# SearXNG — self-hosted metasearch (JSON API)
# ---------------------------------------------------------------------------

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
        }
        if self.engines:
            # Sending categories="general" alongside engines causes SearXNG to
            # widen the search to every general engine (e.g. Bing/Brave), whose
            # non-cannabis spam crowds out targeted engines like google cse.
            params["engines"] = self.engines
        else:
            params["categories"] = "general"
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
        for r in data.get("results") or []:
            if len(results) >= limit:
                break
            if not isinstance(r, dict):
                continue
            url = (r.get("url") or "").strip()
            if not url:
                continue
            # Reject malformed/empty-host SearXNG proxy URLs (e.g. http:///go/v1/...)
            # so they never pollute domain consensus or persist dead links.
            try:
                parsed = urlsplit(url)
            except ValueError:
                continue
            if parsed.scheme not in ("http", "https") or not (parsed.hostname or "").strip():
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
        """Targeted ``site:`` sweeps over curated cannabis forums & archives."""

        def fetch() -> List[Dict[str, Any]]:
            out: List[ProviderResult] = []
            seen: set = set()
            for batch in _SEARXNG_FORUM_BATCHES:
                clauses = " OR ".join(f"site:{d}" for d in batch)
                for r in self._fetch(f"{query} ({clauses})", limit):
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
# Wikipedia — summary search + full-article infobox fetch
# ---------------------------------------------------------------------------

def _flatten_infobox(raw: str) -> str:
    """Convert a Wikipedia ``{{Infobox ...}}`` block into flat ``key = value`` lines."""
    m = re.match(r"\s*\{\{\s*[Ii]nfobox[^\n]*\n", raw)
    if not m:
        return raw
    inner = raw[m.end():].rstrip()
    if inner.endswith("}}"):
        inner = inner[:-2]
    for _ in range(10):
        prev = inner
        inner = re.sub(r"\{\{[^{}]*\}\}", "", inner)
        if inner == prev:
            break

    pairs: Dict[str, List[str]] = {}
    order: List[str] = []
    current_key: Optional[str] = None
    for line in inner.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("|"):
            stripped = stripped[1:].strip()
            if "=" in stripped:
                key, _, value = stripped.partition("=")
                key, value = key.strip(), value.strip()
                if key and key not in pairs:
                    pairs[key] = []
                    order.append(key)
                current_key = key
                if value:
                    pairs[key].append(value)
        elif current_key is not None:
            pairs[current_key].append(stripped)

    lines: List[str] = []
    for key in order:
        value = " ".join(pairs.get(key, []))
        value = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]+)\]\]", r"\1", value)
        value = value.replace("'''", "").replace("''", "")
        value = re.sub(r"\s+", " ", value).strip()
        if value:
            lines.append(f"{key} = {value}")
    return "\n".join(lines)


def _strip_wikitext(text: str) -> str:
    """Wikitext → plain text, preserving infobox fields where lineage lives."""
    blocks: List[tuple] = []
    i = 0
    while i < len(text):
        idx = text.lower().find("{{infobox", i)
        if idx < 0:
            break
        depth, j = 0, idx
        while j < len(text) - 1:
            two = text[j : j + 2]
            if two == "{{":
                depth += 1
                j += 2
            elif two == "}}":
                depth -= 1
                j += 2
                if depth == 0:
                    blocks.append((idx, j))
                    i = j
                    break
            else:
                j += 1
        else:
            break

    sentinel_text = text
    flattened = [_flatten_infobox(text[s:e]) for s, e in blocks]
    for idx, (s, e) in enumerate(blocks):
        sentinel_text = sentinel_text.replace(text[s:e], f"\n\n__INFOBOX_{idx}__\n\n", 1)
    for _ in range(10):
        prev = sentinel_text
        sentinel_text = re.sub(r"\{\{[^{}]*\}\}", "", sentinel_text)
        if sentinel_text == prev:
            break
    for idx, flat in enumerate(flattened):
        sentinel_text = sentinel_text.replace(f"__INFOBOX_{idx}__", flat, 1)
    sentinel_text = re.sub(r"<[^>]+>", "", sentinel_text)
    sentinel_text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]+)\]\]", r"\1", sentinel_text)
    sentinel_text = sentinel_text.replace("'''", "").replace("''", "")
    sentinel_text = re.sub(r"[ \t]+", " ", sentinel_text)
    return sentinel_text.strip()


def _fetch_wikipedia_full_live(title: str, timeout: float = 10.0) -> Optional[str]:
    try:
        with httpx.Client(timeout=timeout, headers={"User-Agent": _WIKI_UA}) as client:
            r = client.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "parse",
                    "format": "json",
                    "page": title,
                    "prop": "wikitext",
                    "redirects": "1",
                },
            )
            if r.status_code != 200:
                return None
            data = r.json()
            if "error" in data:
                return None
            wikitext = (data.get("parse") or {}).get("wikitext", {}).get("*", "")
            return _strip_wikitext(wikitext) if wikitext else None
    except Exception as e:
        logger.warning("Wikipedia full fetch error for %s: %s", title, e)
        return None


def fetch_wikipedia_full(title: str, timeout: float = 10.0) -> Optional[str]:
    """Fetch and TTL-cache plain-text Wikipedia article content (with infobox)."""
    if not title or not title.strip():
        return None

    def live():
        text = _fetch_wikipedia_full_live(title, timeout)
        return {"text": text} if text else None

    out = cached_payload(provider="wikipedia", kind="full", query=title, fetch=live)
    if not isinstance(out, dict):
        return None
    text = out.get("text")
    return text if isinstance(text, str) and text.strip() else None


class WikipediaProvider:
    name = "wikipedia"

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout
        self.ua = _WIKI_UA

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
                        f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote(title.replace(' ', '_'), safe='')}",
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
                    results.append(
                        ProviderResult(
                            title=data.get("title") or title,
                            url=page_url,
                            snippet=extract,
                            source=self.name,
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
    """Return active providers: SearXNG (when SEARXNG_URL is set) + Wikipedia."""
    providers: List[ResearchProvider] = []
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
    providers.append(WikipediaProvider())
    return providers
