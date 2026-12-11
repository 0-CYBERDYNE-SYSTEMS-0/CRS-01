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

import html
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ...graph.agreement import independent_domains
from .names import canonical_strain_name, is_junk_parent_name


# Capitalized-word heuristic for strain names. First token MUST start with an
# uppercase letter or leading cut prefix ('91, 707) — never global re.I!
# Standalone uppercase 'X' is forbidden inside names so 3-way crosses like
# "Skunk #1 X Northern Lights #5 X Haze" split cleanly instead of swallowing X.
# Internal dots before digits ("P.94", "3.0") and tight slashes ("Face/Off")
# are preserved while trailing sentence periods and spaced " / " still split.
_WORD_TOK = r"(?!X\b)[A-Z](?:[A-Za-z0-9&'\-#]|(?:/|\.(?=[0-9]))[A-Za-z0-9])*"
_CONT_TOK = r"(?!X\b)[A-Z0-9#'](?:[A-Za-z0-9&'\-#]|(?:/|\.(?=[0-9]))[A-Za-z0-9])*"
_LEAD_NUM = r"(?:'\d{2}|\d{1,3}[A-Za-z]?)"
_STRAIN_NAME = rf"(?:{_LEAD_NUM}[ \t]+{_WORD_TOK}|{_WORD_TOK})(?:[ \t]+{_CONT_TOK}){{0,3}}"
_OPT_ART = r"(?:(?i:a|an|the)[ \t]+)?"
_OPT_ROLE_PAREN = r"(?:[ \t]*\((?i:female|male|mother|father|dam|sire|seed[ \t]+parent|pollen[ \t]+(?:parent|donor))\))?"

# Trigger verbs use inline (?i:...) ONLY — never global re.I — so _STRAIN_NAME
# cannot greedily swallow lowercase English prose ("it is loved", "as OG Kush").
_PATTERNS = [
    # Wikipedia infobox: "| hybrid = Brazilian Sativa ×\n\nSouth Indian Indica"
    re.compile(rf"(?i:hybrid)\s*=\s*({_STRAIN_NAME})[ \t\n]+[×xX][ \t\n]+({_STRAIN_NAME})"),
    # 3-way explicit cross: "Skunk #1 × Northern Lights #5 × Haze"
    re.compile(
        rf"({_STRAIN_NAME}){_OPT_ROLE_PAREN}[ \t]+[×xX][ \t]+({_STRAIN_NAME}){_OPT_ROLE_PAREN}[ \t]+[×xX][ \t]+({_STRAIN_NAME})"
    ),
    # "Blue Dream × Haze" / "Princess (female) × P.94 (male)"
    re.compile(rf"({_STRAIN_NAME}){_OPT_ROLE_PAREN}[ \t]+[×xX][ \t]+({_STRAIN_NAME})"),
    # "cross of [the] Blue Dream and [the] Haze" / "cross between X and Y"
    re.compile(
        rf"(?i:cross[ \t]+(?:of|between))[ \t]+{_OPT_ART}({_STRAIN_NAME})[ \t]+(?i:and|with)[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
    # "crossing [the] Blue Dream with [an] Haze"
    re.compile(
        rf"(?i:crossing)[ \t]+{_OPT_ART}({_STRAIN_NAME})[ \t]+(?i:with|and|x)[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
    # "combining [genetics from] Zkittlez and/with Gelato"
    re.compile(
        rf"(?i:combining[ \t]+(?:genetics[ \t]+from[ \t]+)?){_OPT_ART}({_STRAIN_NAME})[ \t]+(?i:and|with)[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
    # "comes from [two popular strains -] Zkittlez and Gelato"
    re.compile(
        rf"(?i:comes?[ \t]+from[ \t]+(?:(?:two|a)[ \t]+)?(?:(?:popular|legendary|classic|iconic)[ \t]+)?(?:(?:strains?|cultivars?|parents?)[ \t]*[-:–—][ \t]*)?){_OPT_ART}({_STRAIN_NAME})[ \t]+(?i:and|with)[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
    # "two-parent cross: Zkittlez on one side and Gelato"
    re.compile(
        rf"(?i:two-parent[ \t]+cross[ \t]*:[ \t]*){_OPT_ART}({_STRAIN_NAME})[ \t]+(?:(?i:on[ \t]+one[ \t]+side)[ \t]+)?(?i:and|with)[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
    # "bred from Blue Dream / Haze" or "bred from [the] Blue Dream and [the] Haze"
    re.compile(
        rf"(?i:bred[ \t]+from)[ \t]+{_OPT_ART}({_STRAIN_NAME})[ \t]+(?:/|(?i:and|with))[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
    # "Blue Dream [cutting/female/male] crossed with [an/the] Haze"
    re.compile(
        rf"({_STRAIN_NAME})(?:[ \t]+(?i:cutting|cut|clone|female|male|mother|father))?[ \t]+(?i:crossed[ \t]+with)[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
    # "by/via crossing [the] Blue Dream with [the] Haze"
    re.compile(
        rf"(?i:(?:by|via)[ \t]+crossing)[ \t]+{_OPT_ART}({_STRAIN_NAME})[ \t]+(?i:with|and|x)[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
    # "hybrid of/between [the] Blue Dream and [the] Haze"
    re.compile(
        rf"(?i:hybrid[ \t]+(?:of|between))[ \t]+{_OPT_ART}({_STRAIN_NAME})[ \t]+(?i:and|with)[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
    # "descended from [the] Blue Dream and [the] Haze"
    re.compile(
        rf"(?i:descended[ \t]+from)[ \t]+{_OPT_ART}({_STRAIN_NAME})[ \t]+(?i:and|with)[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
    # "Parents: Blue Dream, Haze" or "Lineage: Haze, Northern Lights #5, and Shiva Skunk"
    re.compile(
        rf"(?i:parents|genetics|lineage)\s*:[ \t]*({_STRAIN_NAME}(?:[ \t]*(?:,[ \t]*(?i:and)?|,|/|(?i:and))[ \t]+{_STRAIN_NAME}){{0,3}})"
    ),
    # parenthetical "(Blue Dream × Haze)"
    re.compile(rf"\([ \t]*({_STRAIN_NAME})[ \t]+[×xX][ \t]+({_STRAIN_NAME})[ \t]*\)"),
    # "is a cross of [the] White Widow and [the] Blueberry"
    re.compile(
        rf"(?i:is[ \t]+a[ \t]+cross[ \t]+of)[ \t]+{_OPT_ART}({_STRAIN_NAME})[ \t]+(?i:and|with)[ \t]+{_OPT_ART}({_STRAIN_NAME})"
    ),
]

# Explicit negation & refutation cues — scoped to the governing clause so a
# refuted cross ("Often mistakenly listed as Jack Herer × Shiva Skunk; it is
# actually Princess × P.94") drops ONLY the negated clause and keeps the true one.
_SENTENCE_NEGATION_RE = re.compile(
    r"\b(?:"
    r"not\s+(?:simply|just|merely|actually|really)\b"
    r"|not\s+(?:a\s+|an\s+|the\s+)?(?:cross|hybrid|descendant|bred|derived|related|parent)\b"
    r"|isn'?t\s+(?:simply|just|merely|a\s+cross|a\s+hybrid|bred)\b"
    r"|wasn'?t\s+(?:bred|crossed|derived)\b"
    r"|no\s+relation\s+to\b|unrelated\s+to\b"
    r"|neither\b.+\bnor\b"
    r"|(?:false|not\s+true|myth|debunked|disproven|misattributed|falsely\s+claimed)\b"
    r"|(?:mistakenly|wrongly|incorrectly|erroneously)\s+(?:listed|claimed|described|attributed|believed|thought|called|credited)\b"
    r"|contrary\s+to\b"
    r")",
    re.IGNORECASE,
)


# Clauses where the subject strain is the ANCESTOR/PARENT of other strains
# rather than the child ("Chemdog 91 is the parent of OG Kush and Sour Diesel",
# "used to breed OG Kush and Sour Diesel", "gave rise to OG Kush and Sour Diesel")
# or where a clause lists human growers/breeders ("discovered by Joe Brand and Pbud").
# Scoped to the governing clause so a later clause describing true parents survives.
_DESCENDANT_OR_BREEDER_CLAUSE_RE = re.compile(
    r"\b(?:"
    r"(?:is|was|serves?\s+as)\s+(?:a\s+|an\s+|the\s+)?(?:(?:famous|legendary|key|primary|foundational|genetic|original|direct)\s+){0,2}"
    r"(?:parent|mother|father|dam|sire|ancestor|progenitor|backbone|foundation)\s+(?:of|to|for|behind)\b"
    r"|(?:gave\s+rise\s+to|spawned|sired|fathered|mothered|birthed)\b"
    r"|used\s+to\s+(?:breed|create|produce|make|develop)\b"
    r"|(?:offspring|progeny|descendants?|children)\s+(?:include|including|are|like|such\s+as)\b"
    r"|(?:bred|crossed)\s+into\b"
    r"|(?:bred|created|discovered|grown|found|selected|developed)\s+by\b"
    r")",
    re.IGNORECASE,
)

# Explicit upward-lineage verbs that genuinely name the subject's own parents;
# if a clause contains BOTH ("bred by MrSoul from Jack Herer × Shiva Skunk"),
# the upward cross itself is valid and should NOT be dropped by "bred by".
_EXPLICIT_PARENT_CUE_RE = re.compile(
    r"(?:[×xX]|\b(?:cross(?:ed)?\s+(?:of|between|with)|crossing|bred\s+from|descended\s+from|hybrid\s+(?:of|between)|comes?\s+from|combining|parents?\s*:|genetics\s*:|lineage\s*:))",
    re.IGNORECASE,
)


def _is_inverted_or_person_clause(sentence: str, match_text: str) -> bool:
    """True when the governing clause describes descendants of the subject or
    attributes creation to human breeders without naming a cross of parents."""
    if not _DESCENDANT_OR_BREEDER_CLAUSE_RE.search(sentence):
        return False
    # Allow "bred by Brothers Grimm by crossing Princess with P.94" — if the
    # clause only hit "bred/created by" AND our match itself is an explicit
    # cross (e.g. "A × B", "crossing A with B", "bred from A and B"), keep it.
    if re.search(
        r"\b(?:is|was|serves?\s+as)\s+(?:a\s+|an\s+|the\s+)?(?:(?:famous|legendary|key|primary|foundational|genetic|original|direct)\s+){0,2}"
        r"(?:parent|mother|father|dam|sire|ancestor|progenitor|backbone|foundation)\s+(?:of|to|for|behind)\b"
        r"|\b(?:gave\s+rise\s+to|spawned|sired|fathered|mothered|birthed)\b"
        r"|\bused\s+to\s+(?:breed|create|produce|make|develop)\b"
        r"|\b(?:offspring|progeny|descendants?|children)\s+(?:include|including|are|like|such\s+as)\b"
        r"|\b(?:bred|crossed)\s+into\b",
        sentence,
        re.IGNORECASE,
    ):
        return True
    # For "bred/discovered by <Person> and <Person>", only keep if the match
    # itself carries an explicit cross cue rather than a bare "Parents:" or list.
    return not _EXPLICIT_PARENT_CUE_RE.search(match_text)


def _normalize_input_text(text: str) -> str:
    """Decode HTML entities and fold Unicode quotes/spaces that otherwise
    split cultivar names mid-token (e.g. 'Black\\u202fCherry\\u202fPie',
    'Chemdog’s Sister', 'Neville&#x27;s Haze')."""
    s = html.unescape(text or "")
    s = s.replace("\u2018", "'").replace("\u2019", "'")
    s = re.sub(r"[\u00a0\u202f\u2009]", " ", s)
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", s)
    return s


def _sentence_around(text: str, start: int, end: int) -> str:
    """Return the clause containing text[start:end] (delimited by . ! ? ; or newline)."""
    left = max(
        text.rfind(".", 0, start),
        text.rfind("!", 0, start),
        text.rfind("?", 0, start),
        text.rfind(";", 0, start),
        text.rfind("\n", 0, start),
    )
    right_candidates = [
        idx
        for idx in (
            text.find(".", end),
            text.find("!", end),
            text.find("?", end),
            text.find(";", end),
            text.find("\n", end),
        )
        if idx != -1
    ]
    right = min(right_candidates) if right_candidates else len(text)
    return text[left + 1 : right].strip()


def _word_safe_excerpt(text: str, start: int, end: int, pad: int = 45, max_len: int = 240) -> str:
    """Extract an excerpt snapped to word boundaries so quotes never begin or end mid-word."""
    lo = max(0, start - pad)
    hi = min(len(text), end + pad)
    if lo > 0 and not text[lo - 1].isspace():
        sp = text.find(" ", lo, start)
        if sp != -1:
            lo = sp + 1
    if hi < len(text) and not text[hi].isspace():
        sp = text.rfind(" ", end, hi)
        if sp != -1:
            hi = sp
    snippet = re.sub(r"\s+", " ", text[lo:hi]).strip()
    if len(snippet) > max_len:
        cut = snippet[:max_len]
        sp = cut.rfind(" ")
        snippet = (cut[:sp] if sp > 40 else cut).strip()
    return snippet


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
        (rf"\bfemale\s+{n}\b", "female"),
        (rf"\bmale\s+{n}\b", "male"),
        (rf"{n}\s+(?:female|mother|dam|seed\s+parent)\b", "female"),
        (rf"{n}\s+(?:male|father|sire|pollen\s+(?:parent|donor))\b", "male"),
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
    # Drop trailing qualifiers and sex words (after infer_parent_role reads them).
    n = re.sub(
        r"\s+(?:strains?|cultivars?|variet(?:y|ies)|landraces?|male|female|mother|father|cutting|cut|clone)$",
        "",
        n,
        flags=re.I,
    )
    return n.strip()


def _parse_multi(token: str) -> List[str]:
    """Split a 'X, Y, and Z' / 'X / Y' / 'X and Y' token into names."""
    parts = re.split(r"\s*(?:,\s*and\s+|,|/|\s+and\s+|&)\s*", token, flags=re.I)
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
    title = _normalize_input_text(result.get("title", "") or "")
    url = result.get("url", "") or ""
    snippet = _normalize_input_text(result.get("snippet", "") or "")
    engine = result.get("source", "unknown")
    text = f"{title}\n{snippet}"
    if not text.strip():
        return []

    claims: List[LineageClaim] = []
    seen: set = set()

    for pat in _PATTERNS:
        for m in pat.finditer(text):
            sentence = _sentence_around(text, m.start(), m.end())
            if _SENTENCE_NEGATION_RE.search(sentence):
                continue
            if _is_inverted_or_person_clause(sentence, m.group(0)):
                continue
            groups = m.groups()
            extras: List[str] = []
            # Multi-name list pattern yields a single group
            if len(groups) == 1:
                names = _parse_multi(groups[0])
                if len(names) >= 2:
                    parent_a, parent_b = names[0], names[1]
                    extras = names[2:4]
                else:
                    continue
            elif len(groups) >= 3:
                parent_a, parent_b = groups[0], groups[1]
                extras = [g for g in groups[2:4] if g]
            else:
                parent_a, parent_b = groups[0], groups[1]

            parent_a = _clean_name(parent_a)
            parent_b = _clean_name(parent_b)
            cleaned_extras: List[str] = []
            for ex in extras:
                ce = _clean_name(ex)
                if (
                    ce
                    and not is_junk_parent_name(ce)
                    and _looks_like_name(ce)
                    and not _same_strain(ce, parent_a)
                    and not _same_strain(ce, parent_b)
                    and not (
                        child_hint
                        and (_same_strain(ce, child_hint) or _matches_subject_name(ce, child_hint))
                    )
                ):
                    cleaned_extras.append(ce)
            extras = cleaned_extras

            # Hygiene: drop prose fragments, truncated prefixes, and descendant
            # crosses where one side is the subject strain itself.
            if is_junk_parent_name(parent_a) or is_junk_parent_name(parent_b):
                continue
            if not (_looks_like_name(parent_a) and _looks_like_name(parent_b)):
                continue
            if _same_strain(parent_a, parent_b):
                continue
            if child_hint and (
                _same_strain(parent_a, child_hint)
                or _same_strain(parent_b, child_hint)
                or _matches_subject_name(parent_a, child_hint)
                or _matches_subject_name(parent_b, child_hint)
            ):
                continue

            key = tuple(sorted([parent_a.lower(), parent_b.lower(), *(e.lower() for e in extras)]))
            # If we already captured a 3-way tuple that contains this 2-way subset
            # from the same snippet, skip the truncated 2-way duplicate.
            if key in seen or any(set(key).issubset(set(prev)) for prev in seen):
                continue
            seen.add(key)

            excerpt = _word_safe_excerpt(text, m.start(), m.end())

            # Confidence scales with pattern specificity + snippet richness.
            base = 0.4
            if snippet and len(snippet) > 200:
                base += 0.1
            if "parent" in excerpt.lower() or "genetics" in excerpt.lower():
                base += 0.15
            if "×" in m.group(0) or "crossed" in m.group(0).lower():
                base += 0.1

            parent_roles = _roles_for_parents([parent_a, parent_b, *extras], sentence)
            if not parent_roles:
                parent_roles = _roles_for_parents([parent_a, parent_b, *extras], text)
            claims.append(
                LineageClaim(
                    child=child_hint or "",
                    parent_a=parent_a,
                    parent_b=parent_b,
                    extra_parents=extras,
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