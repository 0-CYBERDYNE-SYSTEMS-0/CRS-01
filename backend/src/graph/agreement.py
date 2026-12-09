"""Agreement semantics — the single implementation of evidence independence.

Locked with the product owner 2026-08-19, sharpened 2026-09-16:

- The consensus unit is the independent REGISTRABLE DOMAIN — never the raw
  URL, and never a provider-synthesized answer. Ten scraped mirrors of one
  seed-bank page are one voice; an LLM answer is zero voices (it synthesizes
  the very pages it would be counted alongside — circular consensus).
- Provider answers are tagged by their pseudo-URL scheme (``tavily://…``,
  ``perplexity://…``). They stay stored and quarantinable like any
  observation, but they can never count toward COMMUNITY_CONSENSUS here.
- One source URL asserts one parent-SET; two assertions conflict only when
  neither set equals nor contains the other (a subset is a partial telling
  of the same story, not a contradiction).

Both derivations — the KB's ``recompute()`` / ``strain_conflicts()`` and the
pipeline's claim-time tiering in the orchestrator — import from this module
so the rule cannot drift between fresh-claim tiers and derived tiers. Pure
functions only: no DB, no network, directly testable.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterable, Optional, Set, Tuple
from urllib.parse import urlparse

# Provider pseudo-URL schemes whose rows are LLM synthesis, not observations
# of the web (see providers.py: the "answer" payload becomes a standalone
# result under these URLs). Their netloc is literally "answer", which must
# never be treated as an independent domain.
SYNTHESIZED_URL_SCHEMES = frozenset({"tavily", "perplexity"})

# Public suffixes that need THREE labels to reach a registrable domain
# (bbc.co.uk, not co.uk). Hand-curated and deliberately small — the cannabis
# evidence corpus is not a CDN log. Extend only with a real-world miss.
_MULTI_PART_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk",
    "com.au", "net.au", "org.au", "edu.au",
    "co.nz", "net.nz", "org.nz",
    "com.br", "com.mx", "com.ar", "com.co",
    "co.jp", "or.jp", "ne.jp", "ac.jp",
    "com.cn", "com.tw", "com.hk", "com.sg",
    "co.in", "co.za", "com.tr",
})


def is_synthesized_url(url: str) -> bool:
    """True when the URL is a provider-synthesized answer pseudo-URL (or an
    overly-nested archive wrapper that failed to resolve within the unwrap
    depth cap — fail closed so it can neither mint a node nor enter consensus).

    Archive wrappers are unwrapped first (recursively), so a Wayback/archive
    snapshot of a ``tavily://``/``perplexity://`` answer is still recognized
    as synthesis and can never be counted as an independent voice.
    """
    try:
        unwrapped = unwrap_archive_url(url).strip()
        if _is_archive_wrapper(unwrapped):
            return True
        return urlparse(unwrapped).scheme.lower() in SYNTHESIZED_URL_SCHEMES
    except Exception:
        return False


# Wayback Machine snapshot URL: /web/<timestamp>[<modifier>]/<original-url>.
# The modifier (e.g. ``id_``) selects the raw capture; the timestamp may be
# 4–14 digits. The original URL may itself be scheme-less (``www.…``).
_WAYBACK_RE = re.compile(
    r"^https?://web\.archive\.org/web/(\d{4,14})(?:[a-z_]{0,6})?/(.+)$",
    re.IGNORECASE | re.DOTALL,
)

# Archive.today / archive.ph family: the path embeds the original URL.
_ARCHIVE_WRAPPER_HOSTS = frozenset({
    "archive.ph", "archive.is", "archive.today",
    "archive.md", "archive.vn", "archive.fo", "archive.li",
})

_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.IGNORECASE)

_TS_FORMATS = {
    14: "%Y%m%d%H%M%S",
    12: "%Y%m%d%H%M",
    10: "%Y%m%d%H",
    8: "%Y%m%d",
    6: "%Y%m",
    4: "%Y",
}


def _with_scheme(inner: str) -> str:
    """Scheme-less captured URLs (``www.overgrow.com/edge/…``) become
    ``http://…`` so they parse; anything already carrying ``scheme://``
    (including ``tavily://``/``perplexity://`` pseudo-URLs) is untouched."""
    inner = (inner or "").strip()
    if not inner or _SCHEME_RE.match(inner):
        return inner
    return "http://" + inner


def _wayback_epoch(timestamp: str) -> Optional[int]:
    """UTC epoch for a CDX/Wayback timestamp, or None when unparseable."""
    ts = (timestamp or "").strip()
    fmt = _TS_FORMATS.get(len(ts))
    if not fmt:
        return None
    try:
        dt = datetime.strptime(ts, fmt).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return int(dt.timestamp())


def unwrap_archive_url(url: str, max_depth: int = 5) -> str:
    """Return the original URL behind an archive wrapper, recursively.

    Unwraps Wayback Machine snapshots (``web.archive.org/web/<ts>/<orig>``)
    and the archive.today family (``archive.ph/<ts>/https://…``), repeating
    until the URL stops changing or ``max_depth`` steps have run so nested
    wrappers (a Wayback snapshot of an archive.ph capture) resolve all the
    way down. The Internet Archive's own primary items
    (``archive.org/details/…``, ``/stream/…``) are NOT wrappers and are
    returned unchanged so they keep their ``archive.org`` identity.
    Non-archive strings are returned as-is.
    """
    current = (url or "").strip()
    if not current:
        return current
    for _ in range(max(1, int(max_depth))):
        nxt = _unwrap_archive_once(current)
        if nxt == current:
            return current
        current = nxt
    return current


def _unwrap_archive_once(url: str) -> str:
    """Unwrap a single archive wrapper (one layer). See the public helper."""
    raw = (url or "").strip()
    if not raw:
        return raw
    m = _WAYBACK_RE.match(raw)
    if m:
        return _with_scheme(m.group(2))
    try:
        parts = urlparse(raw)
    except ValueError:
        return raw
    host = (parts.hostname or "").lower()
    if host in _ARCHIVE_WRAPPER_HOSTS:
        path = parts.path or ""
        inner_match = re.search(r"https?://", path, re.IGNORECASE)
        if inner_match:
            inner = path[inner_match.start():]
            if parts.query and "?" not in inner:
                inner = f"{inner}?{parts.query}"
            if parts.fragment and "#" not in inner:
                inner = f"{inner}#{parts.fragment}"
            return inner.strip()
    return raw


def parse_wayback_url(
    url: str,
) -> Optional[Tuple[str, str, Optional[int]]]:
    """Parse a Wayback Machine URL into ``(original, wayback_url, epoch)``.

    ``original`` is the unwrapped URL (scheme prepended when absent),
    ``wayback_url`` is the URL as given (whitespace-stripped), and ``epoch``
    is the UTC capture time parsed from the timestamp (None when the digit
    run is not a real date). Returns None for anything that is not a
    ``web.archive.org/web/<ts>/…`` snapshot.
    """
    raw = (url or "").strip()
    m = _WAYBACK_RE.match(raw)
    if not m:
        return None
    return _with_scheme(m.group(2)), raw, _wayback_epoch(m.group(1))


def _is_archive_wrapper(url: str) -> bool:
    """True when ``url`` is still a Wayback or archive.today wrapper."""
    clean = (url or "").strip()
    return bool(clean) and _unwrap_archive_once(clean) != clean


def registrable_domain(url: str) -> Optional[str]:
    """The registrable domain (eTLD+1) a URL belongs to.

    ``www.`` and other subdomains collapse onto their registrable domain
    (``ca.leafly.com`` → ``leafly.com``); ports, case, and path noise are
    ignored. Archive-wrapper URLs resolve to the domain of the ORIGINAL
    page (``web.archive.org/web/2005/http://www.overgrow.com/…`` →
    ``overgrow.com``) so two archived forums count as two independent
    voices while an archived + live copy of the same forum is one. Returns
    None for provider-synthesized pseudo-URLs — they have no domain and
    never represent an independent voice (including a Wayback wrapper
    around one, or an overly-nested wrapper that exceeds the unwrap depth
    cap). Host-less strings keep their identity (as before) so unknown
    schemes degrade gracefully.
    """
    url = unwrap_archive_url(url)
    if _is_archive_wrapper(url):
        return None
    try:
        parsed = urlparse(url)
        if parsed.scheme.lower() in SYNTHESIZED_URL_SCHEMES:
            return None
        host = (parsed.hostname or "").lower()
    except Exception:
        host = ""
    if not host:
        if parsed.scheme.lower() in ("http", "https"):
            return None
        return url.lower() or None
    labels = [l for l in host.split(".") if l]
    if not labels:
        return None
    if len(labels) >= 3 and ".".join(labels[-2:]) in _MULTI_PART_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:]) if len(labels) >= 2 else labels[0]


def independent_domains(urls: Iterable[str]) -> Set[str]:
    """Distinct registrable domains across URLs, excluding synthesized ones."""
    domains: Set[str] = set()
    for url in urls or []:
        if not url:
            continue
        domain = registrable_domain(url)
        if domain:
            domains.add(domain)
    return domains


def parent_sets_conflict(a: Iterable[str], b: Iterable[str]) -> bool:
    """Locked conflict rule: two parent-set assertions conflict only when
    neither set equals nor is a subset of the other."""
    fa, fb = frozenset(a), frozenset(b)
    return fa != fb and not fa <= fb and not fb <= fa


def any_parent_sets_conflict(sets: Iterable[Iterable[str]]) -> bool:
    """True when any pair of parent-sets in the collection conflicts."""
    frozen = [frozenset(s) for s in sets or []]
    for i in range(len(frozen)):
        for j in range(i + 1, len(frozen)):
            if parent_sets_conflict(frozen[i], frozen[j]):
                return True
    return False


# Curated cannabis primary-history domains (forums + lineage databases).
CANNABIS_FORUM_DOMAINS: Tuple[str, ...] = (
    "icmag.com", "overgrow.com", "thcfarmer.com", "rollitup.org",
    "uk420.com", "mrnice.nl", "breedbay.co.uk", "beanbasement.nl",
    "phenohunter.org", "420magazine.com", "opengrow.com",
)
CANNABIS_LINEAGE_DB_DOMAINS: Tuple[str, ...] = ("seedfinder.eu",)


def _host_matches(host: str, domains: Tuple[str, ...]) -> bool:
    h = (host or "").lower().strip(".")
    return any(h == d or h.endswith("." + d) for d in domains)


def classify_source_kind(url: str, engine: str = "") -> str:
    """Classify a source URL into wiki, forum_archive, forum_thread,
    lineage_db, archive_text, synthesized, or web."""
    raw = (url or "").strip()
    if not raw:
        return "web"
    if is_synthesized_url(raw):
        return "synthesized"
    unwrapped = unwrap_archive_url(raw)
    archived = parse_wayback_url(raw) is not None or unwrapped != raw
    try:
        parts = urlparse(unwrapped)
    except ValueError:
        parts = None
    host = ((parts.hostname or "") if parts is not None else "").lower()
    path = (parts.path or "") if parts is not None else ""

    if host == "wikipedia.org" or host.endswith(".wikipedia.org"):
        return "wiki"
    if host == "archive.org" or host.endswith(".archive.org"):
        if path.startswith(("/details/", "/stream/", "/metadata/")) or path in (
            "/details", "/stream", "/metadata",
        ):
            return "archive_text"
    forum = _host_matches(host, CANNABIS_FORUM_DOMAINS)
    lineage = _host_matches(host, CANNABIS_LINEAGE_DB_DOMAINS)
    if archived and forum:
        return "forum_archive"
    if forum:
        return "forum_thread"
    if lineage:
        return "lineage_db"
    if archived:
        return "archive_text"
    return "web"
