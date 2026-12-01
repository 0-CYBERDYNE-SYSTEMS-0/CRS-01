"""Archive discovery providers — Wayback CDX and Internet Archive.

These run only at the top of a research run (orchestrator ``depth == 0``)
and exist to recover lineage evidence from forums that no longer exist and
from digitized books/texts. They write nothing directly: results flow back
through the orchestrator as raw evidence and are merged by
``kb.merge_research_run()`` like any other provider.

Both providers default ON in production but are disabled by the test suite
(``CRS_WAYBACK_CDX_ENABLED=false``, ``CRS_INTERNET_ARCHIVE_ENABLED=false``)
so offline runs make zero network calls.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List

import httpx

from ...graph.agreement import parse_wayback_url
from . import page_fetcher
from .provider_cache import cached_payload
from .providers import ProviderResult, _results_from_payload

logger = logging.getLogger(__name__)

CDX_ENDPOINT = "https://web.archive.org/cdx/search/cdx"
IA_SEARCH_ENDPOINT = "https://archive.org/advancedsearch.php"

# Forums that vanished or restructured — snapshots are the only witnesses.
DEFUNCT_FORUM_DOMAINS: tuple = (
    "overgrow.com",
    "cannabisworld.com",
    "breedbay.co.uk",
    "heavensstairway.com",
    "cannabis.com",
)

_TOKEN_RE = re.compile(r"[^a-z0-9]+")

# Lucene metacharacters that must be backslash-escaped inside a quoted term.
_LUCENE_SPECIAL = frozenset('\\+-!(){}[]^"~*?:/&|')


def _escape_lucene(value: str) -> str:
    r"""Backslash-escape Lucene metacharacters in a user/strain string.

    The query is wrapped in double quotes, but a stray ``"`` or ``\`` still
    breaks out of the term; escaping every special character (including
    ``&&``/``||`` as individual chars) keeps the query well-formed for names
    like ``Chem "91" (Skunk) \\ #5``.
    """
    return "".join(
        ("\\" + ch) if ch in _LUCENE_SPECIAL else ch for ch in (value or "")
    )


def _env_enabled(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _query_tokens(query: str) -> List[str]:
    return [t for t in _TOKEN_RE.split((query or "").lower()) if len(t) >= 2]


def _cdx_rows(payload: Any) -> List[Dict[str, Any]]:
    """Normalize CDX JSON into row dicts.

    The CDX server returns either a list of dicts or (with ``fl``) a list of
    lists whose first row is the field names.
    """
    if not isinstance(payload, list) or not payload:
        return []
    if all(isinstance(row, dict) for row in payload):
        return [row for row in payload if isinstance(row, dict)]
    header = payload[0]
    if not isinstance(header, list):
        return []
    keys = [str(k) for k in header]
    rows: List[Dict[str, Any]] = []
    for row in payload[1:]:
        if isinstance(row, list):
            rows.append(dict(zip(keys, row)))
    return rows


class WaybackCDXProvider:
    """Find archived snapshots of defunct cannabis forums via the CDX API."""

    name = "wayback-cdx"

    def __init__(self, timeout: float = 8.0, max_fetch: int = 4) -> None:
        self.timeout = timeout
        self.max_fetch = max_fetch

    # -- CDX listing --------------------------------------------------------

    def _collect_hits(self, query: str, limit: int) -> List[Dict[str, Any]]:
        tokens = _query_tokens(query)
        out: List[Dict[str, Any]] = []
        try:
            with httpx.Client(timeout=self.timeout) as client:
                for domain in DEFUNCT_FORUM_DOMAINS:
                    params: List[tuple] = [
                        ("url", domain),
                        ("matchType", "domain"),
                        ("output", "json"),
                        ("fl", "timestamp,original,statuscode,mimetype"),
                        ("filter", "statuscode:200"),
                        ("filter", "mimetype:text/html"),
                        ("collapse", "urlkey"),
                        ("limit", str(max(limit, 1))),
                    ]
                    if tokens:
                        params.append(
                            ("filter", "original:.*(" + "|".join(tokens) + ").*")
                        )
                    try:
                        resp = client.get(CDX_ENDPOINT, params=params)
                        if resp.status_code != 200:
                            logger.warning(
                                "Wayback CDX returned HTTP %s", resp.status_code
                            )
                            continue
                        rows = resp.json()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Wayback CDX error for %s: %s", domain, exc)
                        continue
                    out.extend(_cdx_rows(rows))
        except Exception as exc:  # noqa: BLE001 - fail open
            logger.warning("Wayback CDX client error: %s", exc)
            return []

        seen: set = set()
        deduped: List[Dict[str, Any]] = []
        for row in out:
            key = (str(row.get("timestamp") or ""), str(row.get("original") or ""))
            if key in seen or not key[0] or not key[1]:
                continue
            seen.add(key)
            deduped.append(row)
        return deduped

    def search(self, query: str, limit: int = 10) -> List[ProviderResult]:
        if not _env_enabled("CRS_WAYBACK_CDX_ENABLED", True):
            return []
        # The CDX collection limit depends on max_fetch, and the target
        # domains are part of the query — both belong in the cache key so a
        # config change can never reuse a mismatched cache blob.
        effective_limit = max(limit, self.max_fetch)
        cache_extra = (
            f"{limit}|{effective_limit}|{self.max_fetch}|"
            f"{','.join(sorted(DEFUNCT_FORUM_DOMAINS))}"
        )
        hits = _cdx_rows(
            cached_payload(
                provider=self.name,
                kind="cdx",
                query=query,
                extra=cache_extra,
                fetch=lambda: self._collect_hits(query, effective_limit),
            )
        )

        results: List[ProviderResult] = []
        attempts = 0
        for hit in hits:
            # Bound ATTEMPTS, not successes: a run of empty/failed snapshots
            # must not trigger unbounded page fetches.
            if attempts >= self.max_fetch:
                break
            timestamp = str(hit.get("timestamp") or "").strip()
            original = str(hit.get("original") or "").strip()
            if not timestamp or not original:
                continue
            attempts += 1
            snapshot = f"https://web.archive.org/web/{timestamp}id_/{original}"
            extracted = page_fetcher.fetch_and_extract(snapshot)
            if not extracted:
                continue
            text = (extracted.get("text") or "").strip()
            if not text:
                continue
            display = f"https://web.archive.org/web/{timestamp}/{original}"
            parsed = parse_wayback_url(snapshot)
            results.append(
                ProviderResult(
                    title=(extracted.get("title") or original)[:300],
                    url=display,
                    snippet=text[:3000],
                    source=self.name,
                    source_kind=extracted.get("source_kind") or "forum_archive",
                    author_handle=extracted.get("author_handle"),
                    published_at=extracted.get("published_at"),
                    wayback_url=display,
                    archived_at=parsed[2] if parsed else None,
                )
            )
        return results


class InternetArchiveProvider:
    """Search the Internet Archive's ``texts``/``web`` collections."""

    name = "internet-archive"

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout

    def _search(self, query: str, limit: int) -> List[Dict[str, Any]]:
        safe_query = _escape_lucene(query)
        q = (
            f'"{safe_query}" AND (cannabis OR marijuana OR hemp) '
            "AND (collection:texts OR collection:web)"
        )
        params: List[tuple] = [
            ("q", q),
            ("fl[]", "identifier"),
            ("fl[]", "title"),
            ("fl[]", "description"),
            ("fl[]", "creator"),
            ("fl[]", "date"),
            ("fl[]", "subject"),
            ("rows", str(min(max(limit, 1), 20))),
            ("page", "1"),
            ("output", "json"),
        ]
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.get(IA_SEARCH_ENDPOINT, params=params)
                if resp.status_code != 200:
                    logger.warning(
                        "Internet Archive returned HTTP %s", resp.status_code
                    )
                    return []
                data = resp.json()
        except Exception as exc:  # noqa: BLE001 - fail open
            logger.warning("Internet Archive error: %s", exc)
            return []

        docs = ((data or {}).get("response") or {}).get("docs") or []
        out: List[Dict[str, Any]] = []
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            identifier = str(doc.get("identifier") or "").strip()
            if not identifier:
                continue
            title = _first(doc.get("title")) or identifier
            creator = _first(doc.get("creator"))
            date = _first(doc.get("date"))
            subject = doc.get("subject")
            if isinstance(subject, list):
                subject = ", ".join(str(s) for s in subject)
            description = doc.get("description")
            if isinstance(description, list):
                description = " ".join(str(d) for d in description)
            snippet = " ".join(
                str(part)
                for part in (title, creator, date, description, subject)
                if part
            )
            out.append(
                ProviderResult(
                    title=str(title)[:300],
                    url=f"https://archive.org/details/{identifier}",
                    snippet=snippet[:3000],
                    source=self.name,
                    source_kind="archive_text",
                    author_handle=str(creator) if creator else None,
                    published_at=str(date) if date else None,
                ).to_dict()
            )
        return out

    def search(self, query: str, limit: int = 10) -> List[ProviderResult]:
        if not _env_enabled("CRS_INTERNET_ARCHIVE_ENABLED", True):
            return []
        payload = cached_payload(
            provider=self.name,
            kind="search",
            query=query,
            extra=str(limit),
            fetch=lambda: self._search(query, limit),
        )
        return _results_from_payload(payload, self.name)


def _first(value: Any) -> str:
    if isinstance(value, list):
        return str(value[0]) if value else ""
    return "" if value is None else str(value)
