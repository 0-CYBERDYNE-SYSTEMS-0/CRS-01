"""LLM-backed lineage extraction.

Speaks a single OpenAI-compatible ``/chat/completions`` interface configured by
three environment variables:

  * ``CRS_LLM_BASE_URL`` (default ``https://api.openai.com/v1``, or
    ``https://openrouter.ai/api/v1`` when only ``OPENROUTER_API_KEY`` is set)
  * ``CRS_LLM_API_KEY`` (falls back to ``OPENAI_API_KEY`` then ``OPENROUTER_API_KEY``;
    optional for local endpoints like Ollama/vLLM on localhost)
  * ``CRS_LLM_MODEL`` (default ``gpt-4o-mini``)

Every claim passes deterministic textual anchoring against the cited source's
``title + snippet`` before it is kept: a parent name that does not appear in
the cited text, or evidence that is not grounded in it, is dropped. Provenance
is non-negotiable.

Without a configured endpoint the extractor is skipped and callers fall back
to deterministic pattern extraction. Nothing here is allowed to raise.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

_MAX_CHARS_PER_RESULT = 2400
_MAX_TOTAL_CHARS = 14000

_SYSTEM_PROMPT = """\
You are a rigorous cannabis-cultivar research assistant. You extract lineage
(parentage) claims and strain metadata from web-search evidence. Rules:
- Report ONLY what the provided sources state. Never invent names, URLs, or numbers.
- Check parent→child direction strictly: if a source says "X is a parent/ancestor
  of Y", "X gave rise to Y", "Y descended from X", or "X was used to breed Y",
  then Y is the child and X is a parent — NEVER invert them or list descendants
  as parents of the subject strain.
- When a source describes a cross for a DIFFERENT strain (e.g. a descendant or
  related cut), set child to that strain's name, not the subject strain.
- NEVER list human growers, breeders, cut-holders, seedbanks, or collectives
  (e.g. "Pbud", "Joe Brand", "MrSoul", "Shantibaba", "Cookies Fam") as parent
  strains — put breeders/originators in metadata.breeder instead.
- A cross may have 2 or 3 (occasionally more) parents — report all of them.
- Each lineage row MUST cite a source_index (0-based) into the provided results.
- confidence: 0.0-1.0 — how explicitly the source states this parentage.
- parent_roles is optional: a map of parent name → "female" | "male" ONLY
  when the cited source explicitly states sex/role (mother/father, female
  parent, pollen donor, seed parent). Never infer from left/right order.
  Omit the field when the source does not say.
- metadata describes the SUBJECT strain only: extract breeder, strain_type
  (indica/sativa/hybrid), thc_range, and a concise factual summary whenever
  the provided sources explicitly state them; omit fields not stated.
- Respond with strict JSON only, no prose, no markdown fences.\
"""


@dataclass
class LLMExtraction:
    """Structured result of one LLM extraction pass."""
    lineage: List[Dict[str, Any]] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    model: str = ""
    # Token accounting from the provider's usage block. Captured even when
    # the response fails to parse into claims — spend is real whether or not
    # the extraction produced anything.
    usage: Dict[str, int] = field(default_factory=dict)

    @property
    def used(self) -> bool:
        return bool(self.lineage) or bool(self.metadata)


_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _is_local_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local") or host.endswith(".ts.net"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local or ip in _TAILSCALE_CGNAT
    except ValueError:
        return False


_last_llm_error: Optional[str] = None
_last_llm_error_at: Optional[int] = None
_last_llm_ok_at: Optional[int] = None


def _record_llm_error(message: str) -> None:
    global _last_llm_error, _last_llm_error_at
    _last_llm_error = message[:220]
    _last_llm_error_at = int(time.time())


def _record_llm_ok() -> None:
    global _last_llm_error, _last_llm_error_at, _last_llm_ok_at
    _last_llm_error = None
    _last_llm_error_at = None
    _last_llm_ok_at = int(time.time())


def last_llm_error() -> Optional[str]:
    """Return the most recent LLM extractor failure message, if any."""
    return _last_llm_error


def _reset_llm_status_for_tests() -> None:
    global _last_llm_error, _last_llm_error_at, _last_llm_ok_at
    _last_llm_error = None
    _last_llm_error_at = None
    _last_llm_ok_at = None


def _extract_http_error_detail(resp: httpx.Response) -> str:
    """Pull a concise, secret-free error message from an OpenAI/OpenRouter error body."""
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("code")
                if msg:
                    return str(msg).strip()[:180]
            elif isinstance(err, str) and err.strip():
                return err.strip()[:180]
            for key in ("message", "detail"):
                val = payload.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()[:180]
    except Exception:
        pass
    text = (resp.text or "").strip().replace("\n", " ")
    return text[:140] if text else (resp.reason_phrase or "request failed")


def _provider_config() -> tuple[str, str, str]:
    """Return ``(base_url, api_key, model)`` for the OpenAI-compatible endpoint."""
    crs_key = os.environ.get("CRS_LLM_API_KEY", "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()

    explicit_url = os.environ.get("CRS_LLM_BASE_URL", "").strip().rstrip("/")
    if explicit_url:
        base_url = explicit_url
    elif not crs_key and not openai_key and openrouter_key:
        base_url = "https://openrouter.ai/api/v1"
    else:
        base_url = "https://api.openai.com/v1"

    if crs_key:
        api_key = crs_key
    elif explicit_url and _is_local_url(base_url):
        # Local/LAN/Tailscale servers rarely require auth — never forward
        # cloud OPENAI_API_KEY / OPENROUTER_API_KEY credentials to them.
        api_key = ""
    elif "openrouter.ai" in base_url.lower() and openrouter_key:
        api_key = openrouter_key
    else:
        api_key = openai_key or openrouter_key

    model = os.environ.get("CRS_LLM_MODEL", "").strip() or "gpt-4o-mini"
    return (base_url, api_key, model)


def llm_status() -> Dict[str, Any]:
    """Safe, secret-free runtime diagnostics for System Status & health UI."""
    configured = llm_configured()
    base_url, _, model = _provider_config()
    host = (urlparse(base_url).hostname or "") if configured else None
    if not configured:
        state = "unconfigured"
    elif _last_llm_error:
        state = "error"
    else:
        state = "ok"
    return {
        "configured": configured,
        "model": model if configured else None,
        "host": host,
        "status": state,
        "last_error": _last_llm_error,
        "last_error_at": _last_llm_error_at,
        "last_ok_at": _last_llm_ok_at,
    }


def llm_configured() -> bool:
    base_url, api_key, _ = _provider_config()
    if api_key:
        return True
    explicit_url = os.environ.get("CRS_LLM_BASE_URL", "").strip()
    return bool(explicit_url and _is_local_url(base_url))


def _base_url() -> str:
    return _provider_config()[0]


def _model() -> str:
    return _provider_config()[2]


def _build_user_prompt(query: str, results: List[Dict[str, Any]]) -> str:
    blocks: List[str] = []
    total = 0
    for i, r in enumerate(results):
        text = f"{r.get('title', '')}\n{r.get('snippet', '')}"[:_MAX_CHARS_PER_RESULT]
        if total + len(text) > _MAX_TOTAL_CHARS:
            break
        total += len(text)
        blocks.append(f"--- result[{i}] url={r.get('url', '')} ---\n{text}")
    evidence = "\n\n".join(blocks)
    return (
        f"Subject strain: \"{query}\"\n\n"
        f"Search evidence below. Extract the lineage of the subject (and of any\n"
        f"other strain named in the evidence, each with its own source_index).\n"
        f"Also extract subject metadata when stated.\n\n{evidence}\n\n"
        'Return JSON: {"subject": str, "lineage": [{"child": str, '
        '"parents": [str, ...], "parent_roles": {"Name": "female"|"male"}, '
        '"evidence": str, "source_index": int, '
        '"confidence": float}], "metadata": {"summary": str, '
        '"strain_type": str, "thc_range": str, "breeder": str}}'
    )


_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _normalize_text(text: str) -> str:
    """Lowercase, map runs of punctuation/whitespace to single spaces."""
    return _NON_ALNUM_RE.sub(" ", (text or "").lower()).strip()


def _alnum_tokens(text: str) -> List[str]:
    """Lowercased alphanumeric tokens: ``Chem '91`` → ``['chem', '91']``."""
    return _ALNUM_TOKEN_RE.findall((text or "").lower())


def _name_anchored(name: str, anchor: str) -> bool:
    """Boundary-aware token-sequence matcher.

    A name is anchored only when ALL of its alphanumeric tokens appear as a
    contiguous sequence in the cited text, separated only by flexible
    whitespace/hyphen/apostrophe/hash, and bounded on both sides so a name
    can never match *inside* another word. Short or numeric distinguishing
    tokens are kept (``og``, ``d``, ``5``, ``91``) — dropping them would
    collapse ``Chemdawg`` and ``Chemdawg D`` into the same assertion.

    Examples (source text → verdict):
      ``AK-47``   in ``AK47`` / ``AK 47`` / ``AK-47``      → True
      ``OG``      in ``OG Kush``                            → True
      ``OG``      in ``blog``                               → False (boundary)
      ``Chem '91`` in ``Chem '91``                          → True
      ``Chemdawg D`` in ``Chemdawg`` alone                  → False (missing D)
      ``Northern Lights #5`` in ``Northern Lights 5``       → True
    """
    tokens = _alnum_tokens(name)
    if not tokens:
        return False
    lower_anchor = (anchor or "").lower()
    pattern = (
        r"(?<![a-z0-9])"
        + r"[\s\-_'’#./]*".join(re.escape(t) for t in tokens)
        + r"(?![a-z0-9])"
    )
    if re.search(pattern, lower_anchor) is not None:
        return True
    # Also split letter/digit boundaries across punctuation ONLY ("P94" → "P.94",
    # "NL5" → "NL#5" / "NL-5"), without permitting arbitrary whitespace ("G13" ≠ "G 13").
    split_tokens = re.findall(r"[a-z]+|[0-9]+", (name or "").lower())
    if split_tokens and split_tokens != tokens:
        split_pattern = (
            r"(?<![a-z0-9])"
            + r"[.\-#/]+".join(re.escape(t) for t in split_tokens)
            + r"(?![a-z0-9])"
        )
        return re.search(split_pattern, lower_anchor) is not None
    return False


# Explicit parentage-negation cues. Evidence that says the child is NOT a
# cross/hybrid/descendant of the parents is a reason to drop the row, not a
# reason to trust it (the model may be reporting what a source *refutes*).
_PARENTAGE_NEGATION_RE = re.compile(
    r"\b(?:not\s+(?:a\s+)?(?:cross|hybrid|descendant|bred|derived|related|parent)"
    r"|no\s+relation\s+to"
    r"|unrelated\s+to"
    r"|neither\b.+\bnor\b"
    r"|(?:false|not\s+true|myth|rumor|debunked|disproven)\s+that"
    r"|falsely\s+claimed)\b",
    re.IGNORECASE | re.DOTALL,
)


def _evidence_negated(evidence: str) -> bool:
    """True when the evidence explicitly denies the claimed parentage."""
    return bool(_PARENTAGE_NEGATION_RE.search(evidence or ""))


# Clause/sentence boundaries inside a cited title+snippet (semicolon splits
# contrast clauses like "not simply A x B; it is C x D").
_SENTENCE_SPLIT_RE = re.compile(r"[.!?;|\n]+")
# Generic negation words. Used to catch a source sentence that negates the
# claim while the LLM's quote conveniently omitted the negation.
_NEGATION_WORD_RE = re.compile(
    r"\b(?:not|never|no|neither|nor|isn'?t|wasn'?t|aren'?t|false|falsely|myth)\b",
    re.IGNORECASE,
)


def _has_negation_word(text: str) -> bool:
    return bool(_NEGATION_WORD_RE.search(text or ""))


def _evidence_token_overlap(sentence: str, evidence: str) -> float:
    """Fraction of evidence's alphanumeric tokens present in ``sentence``."""
    ev = set(_alnum_tokens(evidence))
    if not ev:
        return 0.0
    return len(ev & set(_alnum_tokens(sentence))) / len(ev)


def _source_negates_claim(evidence: str, anchor: str, names: List[str]) -> bool:
    """True when a cited source sentence that is *relevant* to the claim
    (it names the child or a claimed parent, or shares >=50% of the quote's
    tokens) explicitly negates parentage — even when the LLM's quote dropped
    the negation word."""
    for sentence in _SENTENCE_SPLIT_RE.split(anchor or ""):
        sentence = sentence.strip()
        if not sentence or not _PARENTAGE_NEGATION_RE.search(sentence):
            continue
        if any(_name_anchored(n, sentence) for n in names if n):
            return True
        if _evidence_token_overlap(sentence, evidence) >= 0.5:
            return True
    return False


def _evidence_grounded(evidence: str, anchor: str) -> bool:
    """True when the row's non-empty evidence quote is grounded in the cited
    text: a normalized substring match, or >=70% of its alphanumeric tokens
    (len>=3, or ALL tokens when it has none that long) present in the text.

    Both exact-substring and token-overlap matches are refused when a
    *matching* source sentence carries a negation word that the quote omits
    (e.g. source: "It is false that Subject is a cross of Alpha and Beta" or
    "Subject is not a cross of Alpha and Beta"; quote: "Subject is a cross
    of Alpha and Beta").
    """
    norm = _normalize_text(evidence)
    if not norm:
        return False
    anchor_norm = _normalize_text(anchor)
    matched = norm in anchor_norm
    if not matched:
        tokens = _alnum_tokens(evidence)
        significant = [t for t in tokens if len(t) >= 3] or tokens
        if not significant:
            return False
        anchor_tokens = set(_alnum_tokens(anchor))
        hits = sum(1 for t in significant if t in anchor_tokens)
        if hits / len(significant) < 0.7:
            return False
    if not _has_negation_word(evidence):
        for sentence in _SENTENCE_SPLIT_RE.split(anchor or ""):
            if not _has_negation_word(sentence):
                continue
            if (
                norm in _normalize_text(sentence)
                or _evidence_token_overlap(sentence, evidence) >= 0.5
            ):
                return False
    return True


def _parse_response(raw: str, query: str, results: List[Dict[str, Any]]) -> LLMExtraction:
    """Parse the model's JSON into lineage rows anchored to real URLs."""
    out = LLMExtraction()
    # Strip optional <think>...</think> reasoning blocks emitted by local models.
    text = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S).strip()
    # Tolerate markdown fences if the model added them despite instructions.
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fence:
        text = fence.group(1)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("LLM extractor: unparseable response for %r", query)
        return out

    for row in data.get("lineage") or []:
        try:
            child = str(row.get("child") or query).strip()
            parents = [str(p).strip() for p in (row.get("parents") or []) if str(p).strip()]
            idx = int(row.get("source_index", -1))
        except (TypeError, ValueError):
            continue
        if not child or len(parents) < 1:
            continue
        if idx < 0 or idx >= len(results):
            # Unanchored claim — drop it. Provenance is non-negotiable.
            continue
        src = results[idx]
        if not src.get("url"):
            continue
        # Step 0 deterministic textual anchoring: the cited source text is
        # the only thing that can vouch for the claim. A child or parent name
        # the source never mentions, or evidence not grounded in it, is a
        # hallucination — drop the row (provenance is non-negotiable).
        anchor_text = f"{src.get('title', '')} {src.get('snippet', '')}"
        if not _name_anchored(child, anchor_text):
            logger.info(
                "LLM extractor: dropping unanchored child for %r (%s)",
                query, child,
            )
            continue
        if not all(_name_anchored(p, anchor_text) for p in parents):
            logger.info(
                "LLM extractor: dropping unanchored parent for %r (%s)",
                query, ", ".join(parents),
            )
            continue
        evidence_raw = str(row.get("evidence") or "").strip()
        if not evidence_raw:
            logger.info(
                "LLM extractor: dropping row with no evidence for %r", query
            )
            continue
        if _evidence_negated(evidence_raw):
            logger.info(
                "LLM extractor: dropping negated parentage evidence for %r",
                query,
            )
            continue
        if _source_negates_claim(evidence_raw, anchor_text, [child, *parents]):
            logger.info(
                "LLM extractor: dropping claim the cited source negates for %r",
                query,
            )
            continue
        if not _evidence_grounded(evidence_raw, anchor_text):
            logger.info(
                "LLM extractor: dropping ungrounded evidence for %r", query
            )
            continue
        try:
            conf = float(row.get("confidence", 0.6))
        except (TypeError, ValueError):
            conf = 0.6
        parent_roles: Dict[str, str] = {}
        raw_roles = row.get("parent_roles") or {}
        if isinstance(raw_roles, dict):
            allowed = {p.lower(): p for p in parents}
            for k, v in raw_roles.items():
                name = str(k).strip()
                role = str(v).strip().lower()
                if role not in ("female", "male"):
                    continue
                match = allowed.get(name.lower())
                if match:
                    parent_roles[match] = role
        out.lineage.append({
            "child": child,
            "parents": parents[:4],
            "source_url": src["url"],
            "source_title": str(src.get("title", ""))[:200],
            "source_engine": str(src.get("source", src.get("engine", "llm"))),
            "snippet_excerpt": evidence_raw[:240],
            "confidence": max(0.05, min(0.98, conf)),
            "parent_roles": parent_roles,
        })

    meta = data.get("metadata") or {}
    if isinstance(meta, dict):
        for key in ("summary", "strain_type", "thc_range", "breeder"):
            v = meta.get(key)
            if isinstance(v, str) and v.strip() and len(v.strip()) < 1200:
                out.metadata[key] = v.strip()
    return out


def extract_with_llm(
    query: str,
    results: List[Dict[str, Any]],
    timeout: float = 45.0,
) -> Optional[LLMExtraction]:
    """Run one extraction pass. Returns None when unavailable/failed."""
    if not llm_configured() or not query.strip() or not results:
        return None
    base_url, api_key, model = _provider_config()
    prompt = _build_user_prompt(query, results)

    request_body: Dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    if model.lower().startswith("liquid/lfm"):
        request_body["reasoning"] = {"effort": "low"}
        request_body["max_tokens"] = 1400

    headers: Dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if "openrouter.ai" in base_url.lower():
        headers["HTTP-Referer"] = "http://localhost:3000"
        headers["X-Title"] = "CRS-01"

    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json=request_body,
            )
            if resp.status_code != 200:
                detail = _extract_http_error_detail(resp)
                msg = f"HTTP {resp.status_code}: {detail}"
                _record_llm_error(msg)
                logger.warning("LLM extractor %s for %r", msg, query)
                return None
            data = resp.json()
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"
        _record_llm_error(msg)
        logger.warning("LLM extractor error for %r: %s", query, e)
        return None

    try:
        content = data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        _record_llm_error("Unexpected response payload from LLM provider")
        logger.warning("LLM extractor: unexpected payload shape for %r", query)
        return None

    _record_llm_ok()

    out = _parse_response(content, query, results)
    out.model = _model()
    usage = data.get("usage") or {}
    if isinstance(usage, dict):
        out.usage = {
            k: int(usage[k])
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            if isinstance(usage.get(k), (int, float))
        }
    if out.used:
        logger.info(
            "LLM extractor: %d lineage rows, %d meta fields for %r",
            len(out.lineage), len(out.metadata), query,
        )
    return out
