"""Lineage extraction — turn free-text snippets into structured parent-strain tuples.

Patterns (intentionally redundant — each catches a different way breeders
describe crosses on the open web):

  1. "X × Y" / "X x Y"                  — most common in strain databases
  2. "cross of X and Y"
  3. "bred from X/Y" / "bred from X and Y"
  4. "X crossed with Y"
  5. "X and Y" appearing in a "Parents:" / "Genetics:" / "Lineage:" sentence
  6. parenthetical "(X × Y)" in strain descriptions
  7. JSON-LD schema.org parsing (best-effort — most pages lack it)

Returns a list of LineageClaim records, each anchored to a source URL.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ...graph.agreement import independent_domains
from .names import canonical_strain_name, is_junk_parent_name


# Capitalized-word heuristic for strain names. Catches "Blue Dream", "OG Kush",
# "Silver Haze", "Jack Herer", but rejects "The", "A", etc. Allows hyphens,
# digits, single-quotes (for "Jack's"), and ampersands.
_STRAIN_NAME = r"[A-Z][A-Za-z0-9&'\-#]*(?:[ \t]+[A-Z][A-Za-z0-9&'\-#]*){0,2}"

_PATTERNS = [
    # Wikipedia infobox: "| hybrid = Brazilian Sativa ×\n\nSouth Indian Indica"
    re.compile(rf"hybrid\s*=\s*({_STRAIN_NAME})[ \t\n]+[×xX][ \t\n]+({_STRAIN_NAME})", re.I),
    # "Blue Dream × Haze" / "Blue Dream x Haze" / "Blue Dream X Haze"
    re.compile(rf"({_STRAIN_NAME})[ \t]+[×xX][ \t]+({_STRAIN_NAME})"),
    # "cross of Blue Dream and Haze"
    re.compile(rf"cross[ \t]+of[ \t]+({_STRAIN_NAME})[ \t]+and[ \t]+({_STRAIN_NAME})", re.I),
    # "crossing Blue Dream with Haze" / "crossing Blue Dream and Haze"
    re.compile(rf"crossing[ \t]+({_STRAIN_NAME})[ \t]+(?:with|and|x)[ \t]+({_STRAIN_NAME})", re.I),
    # "bred from Blue Dream / Haze"  or  "bred from Blue Dream and Haze"
    re.compile(rf"bred[ \t]+from[ \t]+({_STRAIN_NAME})[ \t]+(?:/|and|with)[ \t]+({_STRAIN_NAME})", re.I),
    # "Blue Dream crossed with Haze"
    re.compile(rf"({_STRAIN_NAME})[ \t]+crossed[ \t]+with[ \t]+({_STRAIN_NAME})", re.I),
    # "made by crossing Blue Dream with Haze" (active-voice variant)
    re.compile(rf"(?:by|via)[ \t]+crossing[ \t]+({_STRAIN_NAME})[ \t]+(?:with|and|x)[ \t]+({_STRAIN_NAME})", re.I),
    # "hybrid of Blue Dream and Haze"
    re.compile(rf"hybrid[ \t]+of[ \t]+({_STRAIN_NAME})[ \t]+and[ \t]+({_STRAIN_NAME})", re.I),
    # "descended from Blue Dream and Haze"
    re.compile(rf"descended[ \t]+from[ \t]+({_STRAIN_NAME})[ \t]+and[ \t]+({_STRAIN_NAME})", re.I),
    # "Parents: Blue Dream, Haze"  or  "Genetics: Blue Dream and Haze"
    re.compile(rf"(?:parents|genetics|lineage|breeders?)\s*:[ \t]*({_STRAIN_NAME}(?:[ \t]*(?:,|/|and)[ \t]+{_STRAIN_NAME}){{0,3}})", re.I),
    # parenthetical "(Blue Dream × Haze)"
    re.compile(rf"\([ \t]*({_STRAIN_NAME})[ \t]+[×xX][ \t]+({_STRAIN_NAME})[ \t]*\)"),
    # "is a cross of White Widow and Blueberry" (Wikipedia body text)
    re.compile(rf"is[ \t]+a[ \t]+cross[ \t]+of[ \t]+({_STRAIN_NAME})[ \t]+and[ \t]+({_STRAIN_NAME})", re.I),
]


@dataclass
class LineageClaim:
    child: str
    parent_a: str
    parent_b: str
    source_url: str
    source_title: str
    source_engine: str
    snippet_excerpt: str = ""
    confidence: float = 0.5
    raw_text: str = ""
    extra_parents: List[str] = field(default_factory=list)
    # Backend-computed trust tier (see orchestrator.claim_tier). VERIFIED is
    # never set here — it is reserved for human curation (2026-08-19).
    tier: Optional[str] = None
    # parent display-name → female|male|parent. Only filled when the
    # excerpt states the role explicitly; never inferred from order.
    parent_roles: Dict[str, str] = field(default_factory=dict)
    # System One advisory annotations (see decision_engine.py). These are
    # ordering/shading signals only: they never gate a KB write and never
    # influence claim_tier()/recompute(). A grade is a hint, not a truth.
    signal_score: Optional[float] = None
    signal_grade: Optional[str] = None
    relation_class: Optional[str] = None
    echo_flag: Optional[bool] = None
    decision_model: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "child": self.child,
            "parent_a": self.parent_a,
            "parent_b": self.parent_b,
            "source_url": self.source_url,
            "source_title": self.source_title,
            "source_engine": self.source_engine,
            "snippet_excerpt": self.snippet_excerpt,
            "confidence": round(self.confidence, 3),
            "raw_text": self.raw_text,
            "extra_parents": self.extra_parents,
            "tier": self.tier,
            "parent_roles": self.parent_roles,
            "signal_score": self.signal_score,
            "signal_grade": self.signal_grade,
            "relation_class": self.relation_class,
            "echo_flag": self.echo_flag,
            "decision_model": self.decision_model,
        }


def _normalize_name(name: str) -> str:
    """Normalize a strain name to a slug-like canonical form for dedupe."""
    n = name.strip()
    n = re.sub(r"\s+", " ", n)
    # Strip trailing "strain" / "cultivar" qualifiers
    n = re.sub(r"\s+(strain|cultivar|variety)$", "", n, flags=re.I)
    return n


def _name_tokens(token: str) -> List[str]:
    """Split a candidate name into lowercase alphanumeric tokens (# kept,
    so cut/pheno numbers like '#5' survive as tokens)."""
    return re.findall(r"[a-z0-9#]+", (token or "").lower())


# Shop/title decoration a cultivar name can pick up on a product page
# ("Purest Indica Regular Seeds"). Stripped only from the trailing end when
# comparing a candidate against the subject: "Auto Blueberry" keeps its
# leading 'auto' (it is part of the cultivar's identity), while a trailing
# "Regular Seeds" is a shop suffix, not a name.
_SHOP_MODIFIERS = frozenset(
    {"regular", "feminized", "fem", "autoflower", "auto", "seed", "seeds", "cut", "clone"}
)

# Prose tokens that are never part of a cultivar name. A "parent" holding
# one of these is the page's copy talking ("Genetics: History and
# Origins"), not a strain. Real cultivar words (sativa, indica, kush, haze,
# lemon, skunk, lights, …) are deliberately absent.
_PROSE_NAME_TOKENS = frozenset(
    {
        "history", "origins", "origin", "guide", "review", "effects",
        "flavors", "aroma", "terpenes", "genetics", "lineage", "overview",
        "profile", "summary", "seeds", "seed", "regular", "feminized",
        "autoflower",
    }
)


def _looks_like_name(token: str) -> bool:
    """Reject tokens that are obviously not strain names.

    Structural (>= 3 chars) plus a page-heading prose blacklist
    ("History", "Origins", "Guide", …). Generic lineage-sentence
    vocabulary ("cross", "together", …) stays ``is_junk_parent_name``'s
    job, applied by the caller. Landrace descriptors like "Brazilian
    Sativa" or "South Indian Indica" ARE valid strain names in Wikipedia
    infoboxes, so they must survive.
    """
    if not token or len(token.strip()) < 3:
        return False
    words = _name_tokens(token)
    if not words:
        return False
    return not any(w in _PROSE_NAME_TOKENS for w in words)


def _subject_key(name: str) -> str:
    """Comparison key that folds shop decoration and plural drift so
    'Northern Light', 'Northern Lights', and 'Purest Indica Regular Seeds'
    collide with the subject they decorate."""
    tokens = _name_tokens(canonical_strain_name(name or ""))
    while tokens and tokens[-1] in _SHOP_MODIFIERS:
        tokens.pop()
    folded: List[str] = []
    for t in tokens:
        # Trailing plural 's' (len >= 4, never 'ss'): 'lights' → 'light'.
        if len(t) >= 4 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        folded.append(t)
    return " ".join(folded)


def _matches_subject_name(candidate: str, child_hint: str) -> bool:
    """True when ``candidate`` names the SAME cultivar as the subject.

    A pattern like ``Northern Light x Lavender`` on a Northern Lights page
    describes a cross the subject is a parent of (a DESCENDANT cross), not
    the subject's own parents. Exact alias folding catches most of these;
    this also folds shop suffixes and plural drift that alias folding
    misses.
    """
    left = _subject_key(candidate)
    right = _subject_key(child_hint)
    return bool(left) and left == right


def infer_parent_role(parent: str, text: str) -> Optional[str]:
    """Return female/male when ``text`` states the role of ``parent`` explicitly.

    Order in an ``X × Y`` pair is not a signal. Unsexed words like
    "parent" alone are ignored. Missing/blank → None.
    """
    if not parent or not text:
        return None
    n = re.escape(parent.strip())
    if not n:
        return None
    female = (
        rf"(?:female\s+parent|seed\s+parent|mother|dam)"
    )
    male = (
        rf"(?:male\s+parent|pollen\s+(?:parent|donor)|father|sire)"
    )
    patterns = (
        (rf"{n}\s*\(\s*(?:female|mother|dam|seed\s*parent)\s*\)", "female"),
        (rf"{n}\s*\(\s*(?:male|father|sire|pollen\s*(?:parent|donor))\s*\)", "male"),
        (rf"{female}\s*[:\s]+{n}\b", "female"),
        (rf"{male}\s*[:\s]+{n}\b", "male"),
        (rf"{n}\s+(?:is|as)\s+the\s+{female}", "female"),
        (rf"{n}\s+(?:is|as)\s+the\s+{male}", "male"),
        (rf"(?:mothered|mother)\s+by\s+{n}\b", "female"),
        (rf"fathered\s+by\s+{n}\b", "male"),
    )
    for pat, role in patterns:
        if re.search(pat, text, re.I):
            return role
    return None


def _roles_for_parents(parents: List[str], text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for p in parents:
        role = infer_parent_role(p, text)
        if role:
            out[p] = role
    return out


def _strain_key(name: str) -> str:
    """Alias-folded comparison key: 'GSC' and 'Girl Scout Cookies' collide
    once ``canonical_strain_name`` has run, and punctuation/case never
    matter."""
    return canonical_strain_name(name or "").lower().replace("-", " ").strip()


def _same_strain(a: str, b: str) -> bool:
    ka, kb = _strain_key(a), _strain_key(b)
    return bool(ka) and ka == kb


def _clean_name(name: str) -> str:
    """Strip leading articles and trailing qualifiers.

    Cut/pheno numbers (``#4``, ``#5``, ``#1``) are preserved: they name
    distinct historical lines (Gorilla Glue #4, Northern Lights #5).
    """
    n = name.strip()
    n = re.sub(r"^(?:a|an|the)\s+", "", n, flags=re.I)
    n = re.sub(r"^\s*is\s+", "", n, flags=re.I)
    # Keep cut/pheno numbers: "Gorilla Glue #4", "Northern Lights #5",
    # "Skunk #1", "Afghani #1" are distinct historical lines, not noise.
    # Drop trailing "strain"/"cultivar"
    n = re.sub(r"\s+(strain|cultivar|variety|landraces?)$", "", n, flags=re.I)
    return n.strip()


def _parse_multi(token: str) -> List[str]:
    """Split a 'X, Y and Z' / 'X / Y' / 'X and Y' token into names."""
    parts = re.split(r"\s*(?:,|/| and |&)\s*", token)
    cleaned: List[str] = []
    for p in parts:
        n = _clean_name(p)
        if n:
            cleaned.append(n)
    return cleaned


def extract_lineage(
    child_hint: str,
    result: Dict[str, Any],
) -> List[LineageClaim]:
    """Extract parent-strain tuples from a single search result.

    `result` must have keys: title, url, snippet, source (engine).
    Returns a list (possibly empty) of LineageClaim records.
    """
    title = result.get("title", "") or ""
    url = result.get("url", "") or ""
    snippet = result.get("snippet", "") or ""
    engine = result.get("source", "unknown")
    text = f"{title}\n{snippet}"
    if not text.strip():
        return []

    claims: List[LineageClaim] = []
    seen: set = set()

    for pat in _PATTERNS:
        for m in pat.finditer(text):
            groups = m.groups()
            # Pattern #5 yields a single group with multiple names
            if len(groups) == 1:
                names = _parse_multi(groups[0])
                if len(names) >= 2:
                    parent_a, parent_b = names[0], names[1]
                else:
                    continue
            else:
                parent_a, parent_b = groups[0], groups[1]

            parent_a = _clean_name(parent_a)
            parent_b = _clean_name(parent_b)

            # Hygiene: the sentence talking is not lineage. A "parent" that
            # is prose ("cross", "genetics", "together", …) is dropped
            # outright, and a pattern whose side is really the child itself
            # describes a DESCENDANT cross, not the child's own parents.
            if is_junk_parent_name(parent_a) or is_junk_parent_name(parent_b):
                continue
            if not (_looks_like_name(parent_a) and _looks_like_name(parent_b)):
                continue
            if _same_strain(parent_a, parent_b):
                continue
            # Don't claim a strain is its own parent — compare through the
            # alias fold so 'GSC' is recognised as 'Girl Scout Cookies', and
            # through shop-modifier/plural folding so a product title
            # ("Purest Indica Regular Seeds") is recognised as the subject.
            if child_hint and (
                _same_strain(parent_a, child_hint)
                or _same_strain(parent_b, child_hint)
                or _matches_subject_name(parent_a, child_hint)
                or _matches_subject_name(parent_b, child_hint)
            ):
                continue

            key = (parent_a.lower(), parent_b.lower())
            if key in seen:
                continue
            seen.add(key)

            excerpt = text[max(0, m.start() - 40):min(len(text), m.end() + 40)].strip()

            # Confidence scales with pattern specificity + snippet richness.
            base = 0.4
            if snippet and len(snippet) > 200:
                base += 0.1
            if "parent" in excerpt.lower() or "genetics" in excerpt.lower():
                base += 0.15
            if "×" in m.group(0) or "crossed" in m.group(0).lower():
                base += 0.1

            extras: List[str] = []
            parent_roles = _roles_for_parents([parent_a, parent_b, *extras], text)
            claims.append(
                LineageClaim(
                    child=child_hint or "",
                    parent_a=parent_a,
                    parent_b=parent_b,
                    source_url=url,
                    source_title=title[:200],
                    source_engine=engine,
                    snippet_excerpt=excerpt[:240],
                    confidence=min(0.95, base),
                    raw_text=m.group(0),
                    parent_roles=parent_roles,
                )
            )

    return claims


def consensus(claims: List[LineageClaim]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Group claims by (parent_a, parent_b) tuple and compute consensus.

    ``count`` is the number of INDEPENDENT registrable domains asserting the
    tuple (via graph.agreement — never raw URLs, never provider-synthesized
    answers), matching the KB's COMMUNITY_CONSENSUS unit. ``sources`` keeps
    every observing URL for display.
    """
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for c in claims:
        key = (c.parent_a, c.parent_b)
        entry = out.setdefault(key, {"sources": [], "confidences": []})
        entry["sources"].append(
            {"url": c.source_url, "title": c.source_title, "engine": c.source_engine}
        )
        entry["confidences"].append(c.confidence)
    for key, entry in out.items():
        entry["count"] = len(
            independent_domains({s["url"] for s in entry["sources"]})
        )
        if entry["confidences"]:
            entry["avg_confidence"] = round(sum(entry["confidences"]) / len(entry["confidences"]), 3)
    return out