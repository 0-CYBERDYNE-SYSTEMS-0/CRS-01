"""Pluggable System One decision engine — advisory judgements only.

System One is the fast, fuzzy half of the research pipeline: it triages
which fetched pages are worth extracting, grades the resulting claims,
spots echoed/syndicated copy, classifies disputes, and gates recursion.
None of it is authoritative. Every public function here:

  * computes a deterministic, offline answer first (the *fallback*), and
  * optionally asks a small language model to refine that answer, and
  * fails open to the deterministic answer on any error.

Advisory means exactly that: a System One score never gates a KB write,
never mints a strain node, and never touches ``recompute()`` /
``claim_tier()``. Trust tiers (VERIFIED human-only, consensus from 2+
independent registrable domains) are computed by the graph layer from raw
evidence — this module only annotates claims *about* that evidence.

Adapters (opt-in, off unless ``CRS_DECISION_ENABLED`` is truthy):
  * OpenRouter → Liquid LFM (``OPENROUTER_API_KEY``, ``CRS_DECISION_MODEL``)
  * TypeSafe Jev → a local grammar/JSON-schema-constrained endpoint
    (``JEV_BASE_URL`` + ``JEV_API_KEY``)

Both speak the OpenAI ``/chat/completions`` shape. Responses are cached in
the disposable provider cache (keyed on model + kind + SHA256 of the
normalized request) so re-research does not re-bill a decision.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import httpx

from ...graph.agreement import independent_domains, registrable_domain
from .names import _looks_like_cannabis, canonical_strain_name, is_junk_parent_name
from .provider_cache import cached_payload

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary — the closed sets System One may answer with. A model reply
# that leaves these sets is discarded (fallback wins).
# ---------------------------------------------------------------------------

# Claim evidence grades. A = strongly grounded + independently corroborated,
# B = plausible single-source, C = weak/thin, NOISE = not usable evidence.
SIGNAL_GRADES: Tuple[str, ...] = ("A", "B", "C", "NOISE")

# What the claim actually asserts about the relationship.
RELATION_CLASSES: Tuple[str, ...] = (
    "direct_parentage",
    "derived_parentage",
    "lineage_reference",
    "speculative",
    "negated",
)

# How a dispute should be read. Only "unresolved_genuine" stays a live
# contradiction; the others are reasons to weight one side down.
CONFLICT_CLASSES: Tuple[str, ...] = (
    "source_error",
    "temporal_supersession",
    "regional_variant",
    "unresolved_genuine",
)

DETERMINISTIC_MODEL = "deterministic"

# Source kinds a historian treats as primary evidence (mirrors the frontend
# and graph.agreement's archive-unwrapping notion of a real page).
_PRIMARY_KINDS = frozenset(
    {"forum_archive", "forum_thread", "lineage_db", "archive_text"}
)

_GRADE_ORDER: Dict[str, int] = {g: i for i, g in enumerate(SIGNAL_GRADES)}

# A dispute older than ~6 months is a temporal question, not a live one.
_TEMPORAL_WINDOW_SECONDS = 180 * 24 * 3600

_NEGATION_RE = re.compile(
    r"\b(?:not\s+(?:a\s+)?(?:cross|hybrid|descendant|bred|derived|related|parent)"
    r"|no\s+relation\s+to|unrelated\s+to|neither\b.+\bnor\b"
    r"|(?:false|not\s+true|myth|rumor|debunked|disproven)\b"
    r"|falsely\s+claimed)\b",
    re.IGNORECASE | re.DOTALL,
)
_SPECULATION_RE = re.compile(
    r"\b(?:may\s+be|might\s+be|could\s+be|possibly|perhaps|rumou?r"
    r"|believed|thought\s+to|reportedly|allegedly|unconfirmed|speculat"
    r"|some\s+say|it\s+is\s+said)\b",
    re.IGNORECASE,
)
_DIRECT_CROSS_RE = re.compile(
    r"(?:×|crossed\s+with|crossing|cross\s+of|hybrid\s+of"
    r"|\bx\b(?=\s+[A-Z]))",
    re.IGNORECASE,
)
_DERIVED_CROSS_RE = re.compile(
    r"\b(?:bred\s+from|descended\s+from|derived\s+from|parents?\s*:"
    r"|genetics\s*:|lineage\s*:)\b",
    re.IGNORECASE,
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_WS_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Env / adapter configuration
# ---------------------------------------------------------------------------

def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def decision_enabled() -> bool:
    """True only when the operator opted in. Default OFF — the deterministic
    fallback is always available and needs no network."""
    return _env_flag("CRS_DECISION_ENABLED", False)


def decision_model_name() -> str:
    return (
        os.environ.get("CRS_DECISION_MODEL", "").strip()
        or "liquid/lfm-3-1.7b:free"
    )


@dataclass
class DecisionAdapter:
    """One OpenAI-compatible decision endpoint."""

    name: str
    base_url: str
    api_key: str
    model: str
    # TypeSafe Jev accepts a strict json_schema; OpenRouter's Liquid LFM is
    # asked for plain JSON mode (portable across routed providers).
    json_schema: bool = False
    timeout: float = 20.0
    supports_json: bool = True

    def complete(
        self, *, system: str, user: str, schema: Optional[Dict[str, Any]] = None
    ) -> Optional[str]:
        """Return raw model text, or None on any failure (fail-open)."""
        if not self.base_url or not self.api_key:
            return None
        body: Dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
        }
        if self.supports_json:
            if self.json_schema and schema:
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "decision",
                        "strict": True,
                        "schema": schema,
                    },
                }
            else:
                body["response_format"] = {"type": "json_object"}
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(
                    f"{self.base_url.rstrip('/')}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json=body,
                )
                if resp.status_code != 200:
                    logger.info(
                        "decision engine %s HTTP %s", self.name, resp.status_code
                    )
                    return None
                data = resp.json()
            return data["choices"][0]["message"]["content"] or ""
        except Exception as e:  # noqa: BLE001 — nothing here may raise.
            logger.info("decision engine %s error: %s", self.name, e)
            return None


def _typesafe_jev_adapter() -> Optional[DecisionAdapter]:
    key = os.environ.get("JEV_API_KEY", "").strip()
    base = (
        os.environ.get("JEV_BASE_URL", "").strip()
        or os.environ.get("CRS_DECISION_BASE_URL", "").strip()
    )
    if not key or not base:
        return None
    return DecisionAdapter(
        name="jev-typesafe",
        base_url=base,
        api_key=key,
        model=decision_model_name(),
        json_schema=True,
    )


def _openrouter_adapter() -> Optional[DecisionAdapter]:
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        return None
    base = (
        os.environ.get("CRS_DECISION_BASE_URL", "").strip()
        or "https://openrouter.ai/api/v1"
    )
    return DecisionAdapter(
        name="openrouter-liquid",
        base_url=base,
        api_key=key,
        model=decision_model_name(),
        json_schema=False,
    )


def resolve_adapter() -> Optional[DecisionAdapter]:
    """The active adapter, or None when System One is off/unconfigured.

    TypeSafe Jev wins when both are configured: it is grammar-constrained
    (the local, cheap path) and OpenRouter is the fallback.
    """
    if not decision_enabled():
        return None
    return _typesafe_jev_adapter() or _openrouter_adapter()


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return low
    return max(low, min(high, v))


def _fold(value: Any) -> str:
    """Case/punctuation-insensitive comparison key."""
    text = str(value or "").lower().strip().replace("-", " ").replace("'", "")
    return _WS_RE.sub(" ", text)


def _tokens(text: str) -> List[str]:
    return _TOKEN_RE.findall((text or "").lower())


def _get(item: Any, field_name: str, default: Any = "") -> Any:
    if isinstance(item, dict):
        return item.get(field_name, default)
    value = getattr(item, field_name, default)
    return value if value is not None else default


def _parse_json(text: Optional[str]) -> Optional[Any]:
    if not text:
        return None
    raw = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", raw, re.S)
    if fence:
        raw = fence.group(1)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _cache_key_extra(payload: Dict[str, Any]) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _cached_decide(
    adapter: DecisionAdapter,
    kind: str,
    payload: Dict[str, Any],
    *,
    system: str,
    user: str,
    schema: Optional[Dict[str, Any]] = None,
) -> Optional[Any]:
    """Call the adapter through the disposable provider cache (fail-open)."""
    if adapter is None:
        return None
    try:
        raw = cached_payload(
            provider=f"decision-{adapter.name}",
            kind=kind,
            query=adapter.model,
            extra=_cache_key_extra(payload),
            fetch=lambda: adapter.complete(system=system, user=user, schema=schema),
        )
    except Exception as e:  # noqa: BLE001
        logger.info("decision cache failure (%s): %s", kind, e)
        return None
    return _parse_json(raw if isinstance(raw, str) else None)


# ---------------------------------------------------------------------------
# 1. Source triage
# ---------------------------------------------------------------------------

def _source_kind(item: Any) -> Optional[str]:
    kind = _get(item, "source_kind", None) or _get(item, "sourceKind", None)
    if kind:
        return str(kind)
    try:
        from . import page_fetcher

        return page_fetcher.classify_source_kind(str(_get(item, "url", "") or ""))
    except Exception:  # noqa: BLE001
        return None


def _source_quality(kind: Optional[str]) -> float:
    if kind in _PRIMARY_KINDS:
        return 1.0
    if kind == "wiki":
        return 0.8
    if kind == "synthesized":
        return 0.2
    if kind == "web":
        return 0.6
    return 0.55


def _deterministic_triage(
    sources: Sequence[Any], subject: str = ""
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for i, s in enumerate(sources):
        url = str(_get(s, "url", "") or "").strip()
        title = str(_get(s, "title", "") or "")
        snippet = str(_get(s, "snippet", "") or "")
        kind = _source_kind(s)
        reason: Optional[str] = None
        if not url:
            reason = "no_url"
        elif url in seen:
            reason = "duplicate"
        elif not (title or snippet).strip():
            reason = "no_text"
        elif subject and not _looks_like_cannabis(title, None, snippet):
            reason = "off_topic"
        if url:
            seen.add(url)
        quality = _source_quality(kind)
        out.append(
            {
                "index": i,
                "url": url,
                "source_kind": kind,
                "keep": reason is None,
                "score": round(quality if reason is None else 0.0, 3),
                "reason": reason or "informative",
                "decision_model": DETERMINISTIC_MODEL,
            }
        )
    return out


def triage_sources(
    sources: Sequence[Any], *, subject: str = ""
) -> List[Dict[str, Any]]:
    """Decide which fetched sources are worth extracting (advisory).

    Deterministic first: drop empty/duplicate pages and, when a ``subject``
    is given, pages that do not read as cannabis. The model may then refine
    keep/drop for each index — but an all-drop reply is ignored (an honest
    empty set is the pipeline's call, not System One's).
    """
    results = _deterministic_triage(sources, subject)
    adapter = resolve_adapter()
    if adapter is None or not sources:
        return results

    compact = [
        {
            "index": r["index"],
            "url": r["url"],
            "source_kind": r["source_kind"],
            "title": str(_get(sources[r["index"]], "title", ""))[:160],
            "snippet": str(_get(sources[r["index"]], "snippet", ""))[:400],
        }
        for r in results
    ]
    payload = {"kind": "triage", "subject": subject, "sources": compact}
    reply = _cached_decide(
        adapter,
        "triage_sources",
        payload,
        system=(
            "You triage web-search results for a cannabis-breeding lineage "
            "knowledge base. For each source decide whether its text is worth "
            "lineage extraction. Prefer keeping anything that discusses a "
            "cultivar's parents. Reply JSON only."
        ),
        user=(
            "Return {\"sources\": [{\"index\": int, \"keep\": bool, "
            "\"reason\": short string}]} for every index.\n"
            + json.dumps(compact, ensure_ascii=False)
        ),
        schema={
            "type": "object",
            "properties": {
                "sources": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "integer"},
                            "keep": {"type": "boolean"},
                            "reason": {"type": "string"},
                        },
                        "required": ["index", "keep"],
                    },
                }
            },
            "required": ["sources"],
        },
    )
    if not isinstance(reply, dict):
        return results
    by_index = {
        r["index"]: r for r in results
    }
    overrides: List[Tuple[int, bool, str]] = []
    for row in reply.get("sources") or []:
        if not isinstance(row, dict):
            continue
        try:
            idx = int(row.get("index"))
            keep = bool(row.get("keep"))
        except (TypeError, ValueError):
            continue
        if idx not in by_index:
            continue
        overrides.append((idx, keep, str(row.get("reason") or "")[:120]))
    if not overrides or not any(keep for _, keep, _ in overrides):
        # A model that wants to drop everything is not trusted to empty the
        # pipeline; the deterministic triage stands.
        return results
    for idx, keep, reason in overrides:
        row = by_index[idx]
        row["keep"] = keep
        row["reason"] = reason or row["reason"]
        row["decision_model"] = adapter.model
        if not keep:
            row["score"] = 0.0
    return results


# ---------------------------------------------------------------------------
# 2. Claim evaluation
# ---------------------------------------------------------------------------

def _tuple_key(claim: Any) -> Tuple[str, frozenset]:
    child = _fold(_get(claim, "child", ""))
    parents = [
        _get(claim, "parent_a", ""),
        _get(claim, "parent_b", ""),
        *(_get(claim, "extra_parents", []) or []),
    ]
    return child, frozenset(_fold(p) for p in parents if str(p or "").strip())


def _tuples_from_claims(claims: Sequence[Any]) -> Dict[Tuple[str, frozenset], Set[str]]:
    out: Dict[Tuple[str, frozenset], Set[str]] = {}
    for c in claims:
        url = str(_get(c, "source_url", "") or "").strip()
        if not url:
            continue
        out.setdefault(_tuple_key(c), set()).add(url)
    return out


def _relation_class(claim: Any) -> str:
    text = " ".join(
        str(_get(claim, f, "") or "")
        for f in ("snippet_excerpt", "raw_text", "source_title")
    )
    if _NEGATION_RE.search(text):
        return "negated"
    if _SPECULATION_RE.search(text):
        return "speculative"
    if _DIRECT_CROSS_RE.search(text):
        return "direct_parentage"
    if _DERIVED_CROSS_RE.search(text):
        return "derived_parentage"
    return "lineage_reference"


def _signal_score(
    confidence: float, domain_count: int, kind: Optional[str]
) -> float:
    conf = _clamp(confidence, 0.0, 1.0)
    corroboration = min(domain_count, 3) / 3.0
    quality = _source_quality(kind)
    return _clamp(0.55 * conf + 0.30 * corroboration + 0.15 * quality, 0.0, 1.0)


def _grade_from_score(
    score: float, domain_count: int, relation: str
) -> str:
    if relation == "negated" or score < 0.20:
        return "NOISE"
    if domain_count >= 2 and score >= 0.60:
        return "A"
    if score >= 0.42:
        return "B"
    return "C"


def _deterministic_evaluations(
    claims: Sequence[Any],
    sources: Optional[Sequence[Any]] = None,
    echo_urls: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    url_kind: Dict[str, Optional[str]] = {}
    for s in sources or []:
        url = str(_get(s, "url", "") or "").strip()
        if url:
            url_kind[url] = _source_kind(s)
    domain_counts = {
        key: len(independent_domains(urls))
        for key, urls in _tuples_from_claims(claims).items()
    }
    echo = {u.strip() for u in (echo_urls or set()) if u and u.strip()}
    out: List[Dict[str, Any]] = []
    for i, c in enumerate(claims):
        url = str(_get(c, "source_url", "") or "").strip()
        relation = _relation_class(c)
        kind = url_kind.get(url) or _source_kind(c)
        domain_count = domain_counts.get(_tuple_key(c), 0)
        score = _signal_score(
            _get(c, "confidence", 0.5), domain_count, kind
        )
        if relation == "negated":
            score = 0.0
        echoed = bool(url and url in echo)
        if echoed:
            # Echoed/syndicated copy is corroboration-shaped but not
            # independent; discount it rather than drop it.
            score = _clamp(score * 0.7, 0.0, 1.0)
        score = round(score, 3)
        out.append(
            {
                "index": i,
                "signal_score": score,
                "signal_grade": _grade_from_score(score, domain_count, relation),
                "relation_class": relation,
                "echo_flag": echoed,
                "decision_model": DETERMINISTIC_MODEL,
            }
        )
    return out


def _apply_evaluation(claim: Any, ev: Dict[str, Any]) -> None:
    if isinstance(claim, dict):
        claim["signal_score"] = ev["signal_score"]
        claim["signal_grade"] = ev["signal_grade"]
        claim["relation_class"] = ev["relation_class"]
        claim["echo_flag"] = ev["echo_flag"]
        claim["decision_model"] = ev["decision_model"]
        return
    for attr, key in (
        ("signal_score", "signal_score"),
        ("signal_grade", "signal_grade"),
        ("relation_class", "relation_class"),
        ("echo_flag", "echo_flag"),
        ("decision_model", "decision_model"),
    ):
        if hasattr(claim, attr):
            setattr(claim, attr, ev[key])


def evaluate_claims(
    claims: Sequence[Any],
    *,
    sources: Optional[Sequence[Any]] = None,
    echo_urls: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Grade claims A/B/C/NOISE and classify their relation.

    Deterministic first (corroboration × confidence × source quality, with
    echoed copy discounted). Mutates claim objects/dicts in place when they
    expose the advisory fields, and returns the parallel list of verdicts.
    """
    echo_set = {str(u).strip() for u in (echo_urls or []) if str(u or "").strip()}
    results = _deterministic_evaluations(claims, sources, echo_set)
    adapter = resolve_adapter()
    if adapter is None or not claims:
        for r in results:
            _apply_evaluation(claims[r["index"]], r)
        return results

    compact = []
    for r, c in zip(results, claims):
        compact.append(
            {
                "index": r["index"],
                "child": str(_get(c, "child", ""))[:120],
                "parents": [
                    str(_get(c, "parent_a", "")),
                    str(_get(c, "parent_b", "")),
                    *[str(p) for p in (_get(c, "extra_parents", []) or [])],
                ],
                "evidence": str(
                    _get(c, "snippet_excerpt", "") or _get(c, "raw_text", "")
                )[:300],
                "confidence": _get(c, "confidence", 0.5),
                "echoed": r["echo_flag"],
            }
        )
    payload = {"kind": "evaluate", "claims": compact}
    reply = _cached_decide(
        adapter,
        "evaluate_claims",
        payload,
        system=(
            "You grade lineage claims extracted from web evidence for a "
            "cannabis-breeding knowledge base. Allowed signal_grade values: "
            f"{', '.join(SIGNAL_GRADES)}. Allowed relation_class values: "
            f"{', '.join(RELATION_CLASSES)}. Grounded, independently "
            "corroborated claims are A; thin single-source claims are B/C; "
            "claims the evidence negates are NOISE. Reply JSON only."
        ),
        user=(
            "Return {\"claims\": [{\"index\": int, \"signal_grade\": str, "
            "\"relation_class\": str}]} for every index.\n"
            + json.dumps(compact, ensure_ascii=False)
        ),
        schema={
            "type": "object",
            "properties": {
                "claims": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "integer"},
                            "signal_grade": {"enum": list(SIGNAL_GRADES)},
                            "relation_class": {"enum": list(RELATION_CLASSES)},
                        },
                        "required": ["index", "signal_grade", "relation_class"],
                    },
                }
            },
            "required": ["claims"],
        },
    )
    if not isinstance(reply, dict):
        # A failed / non-JSON model reply must never leave claims
        # unannotated: stamp the deterministic fallback verdicts in place
        # and return. Advisory annotations are always present.
        for r in results:
            _apply_evaluation(claims[r["index"]], r)
        return results
    by_index = {r["index"]: r for r in results}
    for row in reply.get("claims") or []:
        if not isinstance(row, dict):
            continue
        try:
            idx = int(row.get("index"))
        except (TypeError, ValueError):
            continue
        target = by_index.get(idx)
        if target is None:
            continue
        grade = str(row.get("signal_grade") or "").upper()
        relation = str(row.get("relation_class") or "")
        applied = False
        if grade in SIGNAL_GRADES:
            target["signal_grade"] = grade
            applied = True
        if relation in RELATION_CLASSES:
            target["relation_class"] = relation
            applied = True
        if applied:
            target["decision_model"] = adapter.model
    # Always apply verdicts in place — deterministic where the model was
    # silent, model-refined where it answered inside the closed vocabulary.
    for r in results:
        _apply_evaluation(claims[r["index"]], r)
    return results


# ---------------------------------------------------------------------------
# 3. Echo detection — near-duplicate copy across registrable domains
# ---------------------------------------------------------------------------

def _shingles(text: str, size: int) -> Set[Tuple[str, ...]]:
    tokens = _tokens(text)
    if len(tokens) < size:
        return set()
    return {tuple(tokens[i : i + size]) for i in range(len(tokens) - size + 1)}


def detect_echo_urls(
    items: Sequence[Any],
    *,
    threshold: float = 0.55,
    shingle_size: int = 4,
) -> List[Dict[str, Any]]:
    """Cluster near-duplicate pages by 4-word shingle Jaccard.

    Pages sharing >= ``threshold`` of their 4-word shingles AND living on
    different registrable domains are one echo cluster: syndicated or
    scraped copy that looks like independent corroboration but is not. The
    first URL in each cluster is the representative.

    Purely deterministic — no model, no network. Same-domain near-dupes are
    ignored: pagination and a site's own repeats are not echoes.
    """
    prepared: List[Tuple[str, Optional[str], Set[Tuple[str, ...]]]] = []
    for item in items:
        url = str(_get(item, "url", "") or "").strip()
        if not url:
            continue
        text = f"{_get(item, 'title', '')} {_get(item, 'snippet', '')}"
        prepared.append((url, registrable_domain(url), _shingles(text, shingle_size)))
    n = len(prepared)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        parent[find(i)] = find(j)

    for i in range(n):
        url_i, dom_i, sh_i = prepared[i]
        if not sh_i:
            continue
        for j in range(i + 1, n):
            url_j, dom_j, sh_j = prepared[j]
            if not sh_j or dom_i is None or dom_j is None:
                continue
            if dom_i == dom_j:
                continue
            inter = len(sh_i & sh_j)
            if not inter:
                continue
            union_size = len(sh_i | sh_j)
            if union_size and inter / union_size >= threshold:
                union(i, j)

    clusters: Dict[int, List[int]] = {}
    for i in range(n):
        clusters.setdefault(find(i), []).append(i)

    out: List[Dict[str, Any]] = []
    for members in clusters.values():
        if len(members) < 2:
            continue
        ordered = sorted(members)
        urls = [prepared[i][0] for i in ordered]
        out.append(
            {
                "representative": urls[0],
                "urls": urls,
                "domains": sorted(
                    {d for d in (prepared[i][1] for i in ordered) if d}
                ),
            }
        )
    out.sort(key=lambda c: c["urls"])
    return out


def echo_url_set(clusters: Sequence[Dict[str, Any]]) -> Set[str]:
    """Every URL that echoes another (keeps the representative out)."""
    out: Set[str] = set()
    for cluster in clusters or []:
        urls = [str(u) for u in (cluster.get("urls") or []) if u]
        out.update(urls[1:])
    return out


# ---------------------------------------------------------------------------
# 4. Conflict classification
# ---------------------------------------------------------------------------

def _entry_sources(entry: Any) -> List[Dict[str, Any]]:
    if isinstance(entry, dict):
        raw = entry.get("sources")
    else:
        raw = getattr(entry, "sources", None)
    out: List[Dict[str, Any]] = []
    if isinstance(raw, (list, tuple)):
        for s in raw:
            if isinstance(s, dict):
                out.append(s)
            else:
                out.append(
                    {
                        "url": str(getattr(s, "url", "") or ""),
                        "observed_at": getattr(s, "observed_at", 0),
                    }
                )
    elif raw is not None:
        out.append({"url": str(raw), "observed_at": 0})
    return out


def _entry_parents(entry: Any) -> Set[str]:
    if isinstance(entry, dict):
        raw = entry.get("parents") or []
    else:
        raw = getattr(entry, "parents", []) or []
    return {_fold(p) for p in raw if str(p or "").strip()}


def _max_observed(entry: Any) -> int:
    stamps: List[int] = []
    for s in _entry_sources(entry):
        try:
            stamps.append(int(s.get("observed_at") or 0))
        except (TypeError, ValueError):
            continue
    if isinstance(entry, dict) and entry.get("observed_at"):
        try:
            stamps.append(int(entry["observed_at"]))
        except (TypeError, ValueError):
            pass
    return max(stamps) if stamps else 0


def _deterministic_conflict_class(
    a: Any, b: Any, echo_urls: Optional[Set[str]]
) -> Dict[str, Any]:
    urls_a = {str(s.get("url") or "").strip() for s in _entry_sources(a)}
    urls_b = {str(s.get("url") or "").strip() for s in _entry_sources(b)}
    echo = echo_urls or set()
    urls_a.discard("")
    urls_b.discard("")
    # Every source on one side is itself a copy of the other side: the
    # "dispute" is an artifact of syndication, not two observers disagreeing.
    if echo and urls_a and urls_b and (
        (urls_a <= echo and not urls_b <= echo)
        or (urls_b <= echo and not urls_a <= echo)
    ):
        return {
            "conflict_class": "source_error",
            "rationale": "one side is entirely echoed/syndicated copy",
        }
    when_a, when_b = _max_observed(a), _max_observed(b)
    if when_a and when_b and abs(when_a - when_b) > _TEMPORAL_WINDOW_SECONDS:
        return {
            "conflict_class": "temporal_supersession",
            "rationale": "assertions come from different eras",
        }
    parents_a, parents_b = _entry_parents(a), _entry_parents(b)
    if parents_a & parents_b:
        return {
            "conflict_class": "regional_variant",
            "rationale": "assertions share parentage but differ in detail",
        }
    return {
        "conflict_class": "unresolved_genuine",
        "rationale": "disjoint parent-sets with no shared ground",
    }


def classify_conflict(
    a: Any,
    b: Any,
    *,
    echo_urls: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Classify ONE pair of conflicting parent-set assertions.

    ``a``/``b`` are assertion entries: ``{"parents": [...], "sources":
    [{"url", "observed_at"}]}`` (dicts or objects). Deterministic first; the
    model may then pick a different class from the closed set. Always
    returns ``{"conflict_class", "rationale", "decision_model"}``.
    """
    echo = {str(u).strip() for u in (echo_urls or []) if str(u or "").strip()}
    verdict = _deterministic_conflict_class(a, b, echo)
    verdict["decision_model"] = DETERMINISTIC_MODEL

    adapter = resolve_adapter()
    if adapter is None:
        return verdict

    payload = {
        "kind": "conflict",
        "a": {"parents": sorted(_entry_parents(a)), "sources": _entry_sources(a)},
        "b": {"parents": sorted(_entry_parents(b)), "sources": _entry_sources(b)},
    }
    reply = _cached_decide(
        adapter,
        "classify_conflict",
        payload,
        system=(
            "You classify contradictions between two parent-set assertions "
            "about one cannabis cultivar. Allowed conflict_class values: "
            f"{', '.join(CONFLICT_CLASSES)}. Reply JSON only."
        ),
        user=(
            "Return {\"conflict_class\": str, \"rationale\": short string}.\n"
            + json.dumps(payload, ensure_ascii=False)
        ),
        schema={
            "type": "object",
            "properties": {
                "conflict_class": {"enum": list(CONFLICT_CLASSES)},
                "rationale": {"type": "string"},
            },
            "required": ["conflict_class"],
        },
    )
    if isinstance(reply, dict):
        cls = str(reply.get("conflict_class") or "")
        if cls in CONFLICT_CLASSES:
            verdict["conflict_class"] = cls
            verdict["rationale"] = str(reply.get("rationale") or verdict["rationale"])[:240]
            verdict["decision_model"] = adapter.model
    return verdict


# ---------------------------------------------------------------------------
# 5. Pending-parent suggestion (constrained to real KB slugs)
# ---------------------------------------------------------------------------

def _match_score(name: str, candidate: str) -> float:
    a, b = _fold(name), _fold(candidate)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    ta, tb = _tokens(a), _tokens(b)
    if ta and tb:
        overlap = len(set(ta) & set(tb)) / len(set(ta) | set(tb))
        ratio = max(ratio, overlap)
        # Acronym match: "gsc" vs "girl scout cookies".
        if len(ta) == 1 and len(ta[0]) >= 2:
            if "".join(t[0] for t in tb) == ta[0]:
                ratio = max(ratio, 0.95)
        if len(tb) == 1 and len(tb[0]) >= 2:
            if "".join(t[0] for t in ta) == tb[0]:
                ratio = max(ratio, 0.95)
    return ratio


def _candidate_rows(candidates: Sequence[Any]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for c in candidates or []:
        if isinstance(c, dict):
            slug = str(c.get("slug") or "").strip()
            name = str(c.get("name") or slug).strip()
        else:
            slug = str(c or "").strip()
            name = slug
        if slug:
            out.append({"slug": slug, "name": name or slug})
    return out


def suggest_pending_parent(
    name: str, *, candidates: Sequence[Any]
) -> Optional[Dict[str, Any]]:
    """Suggest the real KB strain a gated parent name probably means.

    Returns a candidate that EXISTS in ``candidates`` (real KB slugs) with a
    match score, or None when nothing is close enough. Never invents a
    slug: a model answer outside the candidate set is discarded.
    """
    rows = _candidate_rows(candidates)
    if not name or not rows:
        return None

    scored: List[Tuple[float, Dict[str, str]]] = []
    for row in rows:
        score = max(
            _match_score(name, row["name"]),
            _match_score(name, row["slug"]),
        )
        scored.append((score, row))
    scored.sort(key=lambda item: (-item[0], item[1]["slug"]))
    best_score, best = scored[0]
    floor = 0.6

    adapter = resolve_adapter()
    model = DETERMINISTIC_MODEL
    if adapter is not None:
        payload = {
            "kind": "suggest_parent",
            "pending": name,
            "candidates": rows[:40],
        }
        reply = _cached_decide(
            adapter,
            "suggest_pending_parent",
            payload,
            system=(
                "You match a gated parent-strain name to an existing strain "
                "in a knowledge base, or answer null when none match. You may "
                "ONLY choose a slug from the provided candidates. Reply JSON."
            ),
            user=(
                "Return {\"slug\": str|null, \"score\": 0..1}.\n"
                + json.dumps(payload, ensure_ascii=False)
            ),
            schema={
                "type": "object",
                "properties": {
                    "slug": {"type": ["string", "null"]},
                    "score": {"type": "number"},
                },
                "required": ["slug"],
            },
        )
        if isinstance(reply, dict):
            slug = str(reply.get("slug") or "").strip()
            chosen = next((r for r in rows if r["slug"] == slug), None)
            if chosen is not None:
                try:
                    llm_score = _clamp(float(reply.get("score", best_score)))
                except (TypeError, ValueError):
                    llm_score = best_score
                if llm_score > best_score:
                    best, best_score, model = chosen, llm_score, adapter.model

    if best_score < floor:
        return None
    return {
        "slug": best["slug"],
        "name": best["name"],
        "score": round(best_score, 3),
        "decision_model": model,
    }


# ---------------------------------------------------------------------------
# 6. Recursion gate
# ---------------------------------------------------------------------------

def should_recurse_parent(parent: str, *, context: Optional[Dict[str, Any]] = None) -> bool:
    """Whether ``parent`` is worth spending a search on.

    ADVISORY ONLY — never a veto. Skipping a legitimately observed parent
    would stop it from being researched and materialized, silently changing
    edges and tiers, so the orchestrator uses this solely to RANK the
    recursion queue (see ``prioritize_parents``): a False result sorts last
    but is still researched within the node budget. Deterministic; no
    network, no model. Defaults to True: an unknown parent is worth a look.
    """
    ctx = context or {}
    name = str(parent or "").strip()
    if len(name) < 2 or is_junk_parent_name(name):
        return False
    subject = str(ctx.get("subject") or "").strip()
    if subject and _fold(canonical_strain_name(name)) == _fold(
        canonical_strain_name(subject)
    ):
        return False
    visited = {_fold(v) for v in (ctx.get("visited") or [])}
    if _fold(name) in visited:
        return False
    return True


def _parent_claim_priority(parent: str, claims: Sequence[Any]) -> Optional[float]:
    """Highest advisory score (or, pre-grading, a corroboration ×
    confidence proxy) for claims that name ``parent``. None when no claim
    references it."""
    key = _fold(parent)
    best_signal: Optional[float] = None
    domains: Set[str] = set()
    confidences: List[float] = []
    for c in claims or []:
        parents = [
            str(_get(c, "parent_a", "")),
            str(_get(c, "parent_b", "")),
            *[str(p) for p in (_get(c, "extra_parents", []) or [])],
        ]
        if not any(_fold(p) == key for p in parents if p):
            continue
        score = _get(c, "signal_score")
        if score is not None:
            try:
                best_signal = max(best_signal or 0.0, _clamp(float(score)))
            except (TypeError, ValueError):
                pass
        url = str(_get(c, "source_url", "") or "")
        domain = registrable_domain(url)
        if domain:
            domains.add(domain)
        try:
            confidences.append(float(_get(c, "confidence", 0.5)))
        except (TypeError, ValueError):
            pass
    if best_signal is not None:
        return best_signal
    if not confidences:
        return None
    corroboration = min(1.0, len(domains) / 2.0)
    confidence = max(confidences)
    return 0.6 * confidence + 0.4 * corroboration


def parent_priority(
    parent: str,
    *,
    claims: Optional[Sequence[Any]] = None,
    context: Optional[Dict[str, Any]] = None,
) -> float:
    """Advisory priority in [0, 1] for one recursion candidate.

    A stored model ``signal_score`` wins when present; otherwise the
    pre-grading proxy (independent-domain corroboration × confidence) is
    used. Candidates ``should_recurse_parent`` would refuse (junk, self,
    already visited) score below every genuine one — which reorders them,
    never drops them.
    """
    base = _parent_claim_priority(parent, claims or [])
    if base is None:
        base = 0.0
    if not should_recurse_parent(parent, context=context):
        return -1.0 + base / 10.0
    return _clamp(base)


def prioritize_parents(
    parents: Iterable[str],
    *,
    claims: Optional[Sequence[Any]] = None,
    context: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Order the recursion queue by advisory priority, highest first.

    ORDERING ONLY. Every input parent is returned; the caller keeps its own
    deterministic junk/self/visited filters and its own node budget. A
    System One score can promote a parent earlier, never make one vanish.
    """
    unique: List[str] = []
    seen: Set[str] = set()
    for p in parents:
        name = str(p or "").strip()
        if not name:
            continue
        key = _fold(name)
        if key in seen:
            continue
        seen.add(key)
        unique.append(name)
    scored = [(parent_priority(p, claims=claims, context=context), p) for p in unique]
    scored.sort(key=lambda pair: (-pair[0], pair[1].lower()))
    return [p for _, p in scored]


# ---------------------------------------------------------------------------
# Shadow-eval helpers (used by scripts/eval_decision_engine.py)
# ---------------------------------------------------------------------------

def grade_rank(grade: Optional[str]) -> int:
    """Lower is better (A=0 … NOISE=3). Unknown grades sort last."""
    return _GRADE_ORDER.get(str(grade or "").upper(), len(SIGNAL_GRADES))


def benchmark_latency(samples: int = 200) -> Dict[str, Any]:
    """Median per-call latency of the deterministic grader over synthetic
    claims — the always-available path, measured without network."""
    claims = [
        {
            "child": f"child-{i}",
            "parent_a": f"parent-{i}",
            "parent_b": f"other-{i}",
            "extra_parents": [],
            "source_url": f"https://example{i % 7}.com/page",
            "snippet_excerpt": f"child-{i} is a cross of parent-{i} and other-{i}",
            "confidence": 0.5 + (i % 5) / 10.0,
        }
        for i in range(max(1, samples))
    ]
    start = time.perf_counter()
    _deterministic_evaluations(claims, claims)
    elapsed = time.perf_counter() - start
    return {
        "samples": len(claims),
        "total_seconds": round(elapsed, 6),
        "mean_ms": round((elapsed / len(claims)) * 1000, 4),
    }
