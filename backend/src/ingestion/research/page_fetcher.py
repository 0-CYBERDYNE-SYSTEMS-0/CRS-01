"""SSRF-safe full-page fetcher for forum, archive, and lineage pages.

Discovery writes raw evidence only; this module is a *reader*. It fetches a
single candidate URL, strips the Wayback toolbar and chrome, and returns the
page's readable text plus observable provenance (title, author handle,
publish time, source kind). It is deliberately defensive:

- Only ``http``/``https`` URLs are accepted, and only after every hop
  (initial URL and each redirect target) passes :func:`is_safe_fetch_url`:
  no credentials, no ``localhost``/``.local``/``.internal``, and no literal
  or DNS-resolved private / loopback / link-local / multicast / reserved /
  unspecified address (IPv4-mapped IPv6 unwrapped first).
- ``follow_redirects=False`` with a hard cap of three re-validated hops.
- A 512 KB body cap, an 8-second timeout, and fail-open to ``None`` — a
  fetch failure must never take research down.

Results are cached through the disposable provider cache (``page_fetch``)
and gated by ``CRS_PAGE_FETCH_ENABLED`` (default true) so test suites can
keep the network completely off.

Pure stdlib + httpx — no new dependencies.
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import re
import socket
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from ...graph.agreement import (
    is_synthesized_url,
    parse_wayback_url,
    unwrap_archive_url,
)
from .provider_cache import cached_payload
from .providers import CANNABIS_FORUM_DOMAINS, CANNABIS_LINEAGE_DB_DOMAINS

logger = logging.getLogger(__name__)

ALLOWED_FETCH_SCHEMES = frozenset({"http", "https"})
# Only text-ish payloads are readable; everything else is refused before the
# body is touched. Missing/empty Content-Type is treated as unreadable.
ALLOWED_CONTENT_TYPES = frozenset({
    "text/html",
    "application/xhtml+xml",
    "text/plain",
})
# RFC 6598 carrier-grade NAT shared address space — routable-ish but never a
# public web host, and a classic SSRF pivot.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
MAX_RESPONSE_BYTES = 512 * 1024
FETCH_TIMEOUT = 8.0
MAX_REDIRECTS = 3

_USER_AGENT = (
    "Mozilla/5.0 (compatible; CRS-01/1.0; +https://github.com/CRS-01) "
    "research-crawler"
)

_BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".localhost")

# Chrome / non-content elements.
_SKIP_TAGS = frozenset({
    "script", "style", "noscript", "svg", "nav", "footer", "aside",
    "template", "iframe", "object", "embed", "form", "button",
})

_BLOCK_TAGS = frozenset({
    "p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "article", "section", "td", "th", "ul", "ol", "dd",
    "dt", "pre", "figure", "figcaption", "hr", "table", "body",
})

# Forum post bodies, in rough generation order.
_POST_CLASS_HINTS = (
    "message-body",    # XenForo
    "bbwrapper",       # XenForo
    "bbcode",
    "post_message",    # vBulletin / Overgrow / ICMag
    "postcontent",
    "postbody",
    "cooked",          # Discourse
)

_AUTHOR_CLASS_HINTS = ("bigusername", "username", "author")

_SEEDFINDER_HINTS = (
    "lineage", "genetic", "description", "parent", "breeder",
    "pedigree", "strain-info", "strain_info",
)

_PUBLISHED_META_KEYS = frozenset({
    "article:published_time", "date", "dc.date", "dc.date.issued",
    "pubdate", "publishdate", "datepublished", "og:published_time",
})

_WAYBACK_TOOLBAR_RE = re.compile(
    r"<!--\s*BEGIN WAYBACK TOOLBAR INSERT\s*-->.*?"
    r"<!--\s*END WAYBACK TOOLBAR INSERT\s*-->",
    re.IGNORECASE | re.DOTALL,
)

_WS_RE = re.compile(r"[ \t\r\f\v]+")


# ---------------------------------------------------------------------------
# SSRF guard
# ---------------------------------------------------------------------------

def _env_enabled(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def page_fetch_enabled() -> bool:
    return _env_enabled("CRS_PAGE_FETCH_ENABLED", True)


def _host_is_blocked(host: str) -> bool:
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return True
    if host == "localhost":
        return True
    return any(host.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES)


def _ip_is_blocked(address: str) -> bool:
    """True for any address that could reach the local host or a private
    network. IPv4-mapped IPv6 (``::ffff:127.0.0.1``) is unwrapped first."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (ip.version == 4 and ip in _CGNAT)
    )


def _resolve_safe_ip(host: str) -> Optional[str]:
    """Resolve ``host`` and return the FIRST validated public IP, or None.

    Fails closed: empty/blocked host names, DNS failure, or ANY resolved
    address in a non-public range (loopback, private, CGNAT, link-local,
    multicast, reserved, unspecified) yields ``None``. The returned value is
    an IP literal, so the TCP connection can be pinned to exactly the
    address that was validated (no second, rebindable DNS lookup).
    """
    host = (host or "").strip().lower().rstrip(".")
    if not host or _host_is_blocked(host):
        return None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return None if _ip_is_blocked(host) else str(literal)
    try:
        infos = socket.getaddrinfo(
            host, None, proto=socket.IPPROTO_TCP, type=socket.SOCK_STREAM,
        )
    except (socket.gaierror, OSError, UnicodeError):
        return None
    validated: Optional[str] = None
    for info in infos:
        sockaddr = info[4] if len(info) > 4 else ()
        if not sockaddr:
            continue
        candidate = sockaddr[0]
        if _ip_is_blocked(candidate):
            return None
        if validated is None:
            validated = candidate
    return validated


def is_safe_fetch_url(url: str) -> bool:
    """True only when ``url`` is safe to fetch from this process.

    Validates the scheme, rejects credentials and local host names, and
    rejects literal IPs plus every DNS-resolved address for a hostname in a
    non-public range. DNS failure is treated as unsafe (fail closed).
    """
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parts = urlsplit(raw)
        scheme = (parts.scheme or "").lower()
        username = parts.username
        password = parts.password
        host = (parts.hostname or "").strip().lower()
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return False
    if scheme not in ALLOWED_FETCH_SCHEMES:
        return False
    if username or password:
        return False
    return _resolve_safe_ip(host) is not None


class _PinnedSyncBackend(httpcore.SyncBackend):
    """Sync backend that pins every TCP connection to a validated IP.

    ``is_safe_fetch_url``/``_resolve_safe_ip`` validate a host once, but
    ``httpx``/``httpcore`` would otherwise resolve it AGAIN on connect — a
    classic DNS-rebinding hole (the first lookup returns a public IP we
    approve, the second returns ``127.0.0.1``). Overriding ``connect_tcp``
    closes it: the hostname is resolved exactly once, validated, and the
    socket is opened directly against the resulting IP. TLS verification and
    the ``Host``/SNI headers are unaffected because the transport still
    knows the real hostname.
    """

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options=None,
    ):
        safe_ip = _resolve_safe_ip(host)
        if safe_ip is None:
            raise httpcore.ConnectError(f"Blocked host: {host}")
        return super().connect_tcp(
            safe_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


class _SafeHTTPTransport(httpx.HTTPTransport):
    """``httpx`` transport whose connection pool pins to validated IPs.

    ``httpx.create_ssl_context(verify=True)`` preserves certificate
    verification and SNI; only the TCP peer address is forced.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=True),
            network_backend=_PinnedSyncBackend(),
        )


# ---------------------------------------------------------------------------
# Source-kind classification
# ---------------------------------------------------------------------------

def _host_matches(host: str, domains) -> bool:
    host = (host or "").lower()
    if not host:
        return False
    for domain in domains:
        domain = (domain or "").lower()
        if domain and (host == domain or host.endswith("." + domain)):
            return True
    return False


def classify_source_kind(url: str, engine: str = "") -> str:
    """Classify where a result came from.

    Returns one of ``synthesized``, ``wiki``, ``forum_archive``,
    ``forum_thread``, ``lineage_db``, ``archive_text``, or ``web``.
    Archive wrappers resolve to the underlying page's identity, so an
    archived ``overgrow.com`` thread is a ``forum_archive`` while a live one
    is a ``forum_thread``.
    """
    raw = (url or "").strip()
    if not raw:
        return "web"
    if is_synthesized_url(raw):
        return "synthesized"
    unwrapped = unwrap_archive_url(raw)
    wayback = parse_wayback_url(raw)
    try:
        parts = urlsplit(unwrapped)
    except ValueError:
        parts = None
    host = ((parts.hostname or "") if parts is not None else "").lower()
    path = (parts.path or "") if parts is not None else ""
    archived = wayback is not None or unwrapped != raw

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


# ---------------------------------------------------------------------------
# HTML extraction
# ---------------------------------------------------------------------------

class _PageParser(HTMLParser):
    """Collects title, body text, forum posts, and provenance from HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: List[str] = []
        self.generic_parts: List[str] = []
        self.seedfinder_parts: List[str] = []
        self.posts: List[Dict[str, Any]] = []
        self.published_at: Optional[str] = None
        self.author_handle: Optional[str] = None
        self._stack: List[Dict[str, Any]] = []
        self._skip = 0
        self._title_depth = 0
        self._cur_post: Optional[Dict[str, Any]] = None
        self._post_depth = 0
        self._seedfinder_depth = 0

    # -- tag handling -------------------------------------------------------

    def _handle_meta(self, attrs: Dict[str, str]) -> None:
        key = (
            attrs.get("property") or attrs.get("name") or attrs.get("itemprop") or ""
        ).strip().lower()
        content = (attrs.get("content") or "").strip()
        if content and key in _PUBLISHED_META_KEYS and not self.published_at:
            self.published_at = content

    def handle_starttag(self, tag, attrs) -> None:
        attrs = {k.lower(): (v or "") for k, v in attrs}
        cls = (attrs.get("class") or "").lower()
        ident = (attrs.get("id") or "").lower()
        is_skip = tag in _SKIP_TAGS
        is_post = (not is_skip) and any(h in cls for h in _POST_CLASS_HINTS)
        is_seedfinder = (not is_skip) and any(
            h in cls or h in ident for h in _SEEDFINDER_HINTS
        )
        ctx = {
            "tag": tag,
            "skip": is_skip,
            "post": is_post,
            "seedfinder": is_seedfinder,
            "author": any(h in cls for h in _AUTHOR_CLASS_HINTS),
        }
        self._stack.append(ctx)

        if is_skip:
            self._skip += 1
            return
        if self._skip:
            return

        if tag == "title":
            self._title_depth += 1
        if tag == "meta":
            self._handle_meta(attrs)

        dt = (attrs.get("datetime") or "").strip()
        if dt and not self.published_at:
            self.published_at = dt

        author = (attrs.get("data-author") or "").strip()
        if author:
            if self._cur_post is not None and not self._cur_post.get("author"):
                self._cur_post["author"] = author
            if not self.author_handle:
                self.author_handle = author

        if is_seedfinder:
            self._seedfinder_depth += 1
        if is_post:
            if self._post_depth == 0:
                self._cur_post = {
                    "author": None,
                    "datetime": dt or None,
                    "parts": [],
                }
                self.posts.append(self._cur_post)
            self._post_depth += 1
        if tag == "br":
            self._append_break()

    def handle_startendtag(self, tag, attrs) -> None:
        if tag == "br":
            self._append_break()

    def handle_endtag(self, tag) -> None:
        while self._stack:
            ctx = self._stack.pop()
            if ctx["skip"]:
                self._skip = max(0, self._skip - 1)
            if ctx["seedfinder"] and self._seedfinder_depth > 0:
                self._seedfinder_depth -= 1
            if ctx["post"] and self._post_depth > 0:
                self._post_depth -= 1
                if self._post_depth == 0:
                    self._cur_post = None
            if ctx["tag"] == tag:
                break
        if tag == "title" and self._title_depth:
            self._title_depth -= 1
        if tag in _BLOCK_TAGS:
            self._append_break()

    def _append_break(self) -> None:
        if self._skip:
            return
        self.generic_parts.append("\n")
        if self._cur_post is not None:
            self._cur_post["parts"].append("\n")
        if self._seedfinder_depth:
            self.seedfinder_parts.append("\n")

    def handle_data(self, data) -> None:
        if self._skip or not data:
            return
        if self._title_depth:
            self.title_parts.append(data)
            return
        if any(c["author"] for c in self._stack):
            candidate = data.strip()
            if self._cur_post is not None:
                if candidate and not self._cur_post.get("author"):
                    self._cur_post["author"] = candidate
                return
            if candidate and not self.author_handle:
                self.author_handle = candidate
        self.generic_parts.append(data)
        if self._cur_post is not None:
            self._cur_post["parts"].append(data)
        if self._seedfinder_depth:
            self.seedfinder_parts.append(data)


def _collapse_ws(text: str) -> str:
    return _WS_RE.sub(" ", text or "")


def _normalize_lines(text: str) -> str:
    lines = [_collapse_ws(line).strip() for line in (text or "").split("\n")]
    return "\n".join(line for line in lines if line)


def _strip_wayback_toolbar(html: str) -> str:
    return _WAYBACK_TOOLBAR_RE.sub("", html or "")


def extract_page_content(url: str, html: str) -> Dict[str, Any]:
    """Extract readable text + provenance from an HTML page.

    Forum posts are rendered as ``author: body`` blocks when markup exposes
    them; SeedFinder gets line-preserving lineage text (``×`` and ``»»»``
    parent trees survive); everything else falls back to generic text.
    """
    kind = classify_source_kind(url)
    parser = _PageParser()
    try:
        parser.feed(_strip_wayback_toolbar(html))
        parser.close()
    except Exception:  # noqa: BLE001 - malformed HTML must not raise
        logger.debug("HTML parse failed for %s", url, exc_info=True)

    title = _collapse_ws("".join(parser.title_parts)).strip()
    generic = _normalize_lines("".join(parser.generic_parts))
    author = parser.author_handle
    published = parser.published_at
    posts = parser.posts

    if kind == "lineage_db" and "seedfinder" in (url or "").lower():
        seedfinder = _normalize_lines("".join(parser.seedfinder_parts))
        text = seedfinder or generic
    elif posts:
        rendered: List[str] = []
        for post in posts:
            body = _normalize_lines("".join(post.get("parts") or []))
            if not body:
                continue
            handle = post.get("author")
            rendered.append(f"{handle}: {body}" if handle else body)
        text = "\n\n".join(rendered) or generic
        if not author:
            author = next((p.get("author") for p in posts if p.get("author")), None)
        if not published:
            published = next(
                (p.get("datetime") for p in posts if p.get("datetime")), None
            )
    else:
        text = generic

    text = text[:8000]
    if not title:
        first_line = text.split("\n", 1)[0].strip()
        title = first_line[:160]

    return {
        "url": url,
        "title": title,
        "text": text,
        "source_kind": kind,
        "author_handle": author,
        "published_at": published,
    }


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

def _content_type_allowed(value: Optional[str]) -> bool:
    """True only for the text-ish media types we can actually read.

    The media type is compared case-insensitively ignoring parameters
    (``text/html; charset=utf-8`` → ``text/html``). Everything else — PDFs,
    images, audio/video, archives, ``application/octet-stream`` — and a
    missing/empty header are refused before the body is read.
    """
    media_type = (value or "").split(";", 1)[0].strip().lower()
    return media_type in ALLOWED_CONTENT_TYPES


def _content_encoding_allowed(value: Optional[str]) -> bool:
    """True only when the response body is uncompressed (missing or identity).

    Because ``_read_response`` streams raw bytes to enforce a strict memory
    cap, a server that ignores ``Accept-Encoding: identity`` and sends
    ``gzip``/``br``/``deflate`` must be refused rather than decoded as UTF-8
    garbage.
    """
    enc = (value or "").strip().lower()
    return enc in ("", "identity")


def _read_response(response) -> Optional[str]:
    """Read a streamed body, hard-capped at ``MAX_RESPONSE_BYTES``.

    Each chunk is sliced to the remaining budget BEFORE being appended, and
    the loop stops the instant the cap is reached, so buffered memory never
    exceeds the cap even for a hostile/oversized stream.
    """
    buf = bytearray()
    for chunk in response.iter_raw(chunk_size=16384):
        if not chunk:
            continue
        remaining = MAX_RESPONSE_BYTES - len(buf)
        if remaining <= 0:
            break
        buf.extend(chunk[:remaining])
        if len(buf) >= MAX_RESPONSE_BYTES:
            break
    if not buf:
        return None
    return bytes(buf).decode("utf-8", "replace")


def _new_client() -> httpx.Client:
    """Build a client whose connections pin to validated IPs.

    Tests monkeypatch ``page_fetcher.httpx.Client``; the ``transport`` kwarg
    keeps the real path (TLS verify + SNI + pinned TCP) in production while
    the injected fake ignores it.
    """
    return httpx.Client(
        timeout=FETCH_TIMEOUT,
        follow_redirects=False,
        transport=_SafeHTTPTransport(),
    )


def _fetch_html(url: str) -> Optional[str]:
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not is_safe_fetch_url(current):
            logger.info("blocked unsafe fetch URL: %s", current)
            return None
        try:
            with _new_client() as client:
                with client.stream(
                    "GET",
                    current,
                    headers={
                        "User-Agent": _USER_AGENT,
                        # Never negotiate compression: a gzip bomb must not be
                        # able to expand past the byte cap during decoding.
                        "Accept-Encoding": "identity",
                    },
                ) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            return None
                        current = urljoin(current, location)
                        continue
                    if response.status_code != 200:
                        return None
                    if not _content_type_allowed(
                        response.headers.get("content-type")
                    ):
                        logger.info(
                            "refused non-text content-type for %s: %s",
                            current,
                            response.headers.get("content-type"),
                        )
                        return None
                    if not _content_encoding_allowed(
                        response.headers.get("content-encoding")
                    ):
                        logger.info(
                            "refused compressed content-encoding for %s: %s",
                            current,
                            response.headers.get("content-encoding"),
                        )
                        return None
                    return _read_response(response)
        except Exception as exc:  # noqa: BLE001 - fetch must fail open
            logger.warning("page fetch failed for %s: %s", current, exc)
            return None
    return None


def fetch_and_extract(url: str) -> Optional[Dict[str, Any]]:
    """Fetch and extract a single page, cached, failing open to ``None``."""
    if not page_fetch_enabled():
        return None
    clean = (url or "").strip()
    if not clean:
        return None

    def fetch() -> Optional[Dict[str, Any]]:
        html = _fetch_html(clean)
        if html is None:
            return None
        extracted = extract_page_content(clean, html)
        if not (extracted.get("text") or "").strip() and not (extracted.get("title") or "").strip():
            return None
        return extracted

    try:
        return cached_payload(
            provider="page_fetch",
            kind="extract",
            query=clean,
            # Hash the exact URL into the key: ``canonical_identity``
            # collapses slug punctuation, so ``/a-b`` and ``/a_b`` would
            # otherwise share one cache entry. The digits keep two real
            # URLs apart.
            extra=f"v1:{hashlib.sha256(clean.encode('utf-8')).hexdigest()[:16]}",
            fetch=fetch,
        )
    except Exception:  # noqa: BLE001 - cache must never break a fetch
        logger.debug("page fetch cache failure for %s", clean, exc_info=True)
        try:
            return fetch()
        except Exception:  # noqa: BLE001
            return None
