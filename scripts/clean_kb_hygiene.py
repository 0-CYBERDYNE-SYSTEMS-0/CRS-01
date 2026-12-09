#!/usr/bin/env python3
"""Non-destructive KB hygiene pass informed by the Grower & Breeder Corpus Audits.

Follows AGENTS.md invariants strictly:
- NEVER deletes rows from ``lineage_sources`` or ``claims`` (append-only).
  Proven junk, inverted, or negated observations are flagged ``quarantined=1``.
- Collapses duplicate ``strains`` rows by attaching the duplicate slug onto
  the canonical strain's ``aliases_json`` before removing the redundant index
  row, so ``kb.recompute()`` re-derives unified edges from the raw observations.
- Fixes lowercase display names and strips scraped Markdown/Summary prefixes.
- Removes dead empty-host SearXNG proxy redirect rows (``http:///go/v1/...``)
  and off-topic Wikipedia ``/wiki/Runt`` from ``sources``.
- Finishes with ``kb.recompute()`` so every tier, edge, and confidence matches
  the evidence honestly.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from src.graph import kb  # noqa: E402

# Duplicate strain index rows -> canonical slug (duplicate slug becomes alias).
DUPLICATE_MERGES: dict[str, str] = {
    "brazil-sativa": "brazilian-sativa",
    "trianglekush": "triangle-kush",
    "afghan": "afghani",
    "indigenous-afghan": "afghani",
    "c-99": "cinderella-99",
    "chemdog": "chemdawg",
    "cherrypie": "cherry-pie",
    "star-dawg": "stardawg",
    "silver-shining-haze": "shining-silver-haze",
}

# Proven non-strain junk / prose / breeder-sink nodes (quarantine all rows
# referencing them and remove from the derived strains index).
JUNK_SLUGS: set[str] = {
    "cookietype",
    "two-dog-seeds",
    "as-og-kush",
    "of-purple-punch",
    "different-cookies",
    "infamous-skunk",
    "legendary-haze",
    "robust-skunk",
    "lights-purest-indica",
    "hawaiian--purest-indica",
    "northern-lights-x",
    "skunk-northern-lights",
    "black",
    "cherry-pie-phenotypes",
    "durban-poison-genetics",
    "emerald-triangle-genetics",
    "thai-genetics",
    "thai-landrace-strains",
    "related-breeding-projects",
    "history",
    "origins",
    "unknown",
    "u-v-w",
    "y-z",
    "cannabis-indica",
    "cannabis-sativa",
    "purest-indica-regular",
    "feminized-mendopruplekush",
    "legacy-florida-og",
}

# Proven inverted/negated/polluted (child_slug, parent_slug) pairs to quarantine.
BAD_EDGE_PAIRS: list[tuple[str, str]] = [
    # Chemdawg: 1991 bagseed — all 4 active edges are inverted descendants/self-loop
    ("chemdawg", "chemdawg"),
    ("chemdawg", "og-kush"),
    ("chemdawg", "sour-diesel"),
    ("chemdawg", "tang-tang"),
    # Cinderella 99: inverted descendant Haze x Cinderella 99
    ("cinderella-99", "haze"),
    # Northern Lights: inverted descendant Northern Light x Lavender
    ("northern-lights", "lavender"),
    # Purest Indica: inverted descendant Sour Diesel x Purest Indica
    ("purest-indica", "sour-diesel"),
    # Black Cherry Punch: SeedFinder deep-ancestor scrape + grandparent shorthand
    ("black-cherry-punch", "afghani"),
    ("black-cherry-punch", "purest-indica"),
    ("black-cherry-punch", "cherry-pie"),
    # Blockhead: Blockberry (Blockhead Buds) breeder-vs-strain pollution
    ("blockhead", "black-cherry-punch"),
    ("blockhead", "tropicana-cookies"),
    ("blockhead", "skunk"),
    # Tropicana Cookies: erroneous YouTube substitution Clementine for Tangie
    ("tropicana-cookies", "clementine"),
    # Heirloom landraces with inverted modern hybrids
    ("thai-sativa", "afghani"),
    ("thai-sativa", "blueberry"),
    ("thai-sativa", "silver-shining-haze"),
    ("thai-sativa", "shining-silver-haze"),
    ("oaxacan-gold", "colombian-gold"),
    ("oaxacan-gold", "highland-oaxacan"),
    ("chocolate-thai", "chocolate-thai-f2"),
    ("chocolate-thai", "og-chocolate-thai"),
    # Shining Silver Haze: inverted Haze Berry (Blueberry x Shining Silver Haze)
    ("silver-shining-haze", "blueberry"),
    ("silver-shining-haze", "shining-silver-haze"),
    ("shining-silver-haze", "blueberry"),
    ("shining-silver-haze", "shining-silver-haze"),
]

# Obvious scraped prose/HTML-fusion junk inside the unresolved-parent queue.
JUNK_PENDING_PARENTS: set[str] = {
    "cinderella",
    "sour-applesour-diesel",
    "space-queenromulan",
    "white",
    "og-foundation",
    "chem",
    "sister",
    "afghanistan",
    "colombia",
    "zsunami",
    "durban-sherbet",
}

DISPLAY_NAME_FIXES: dict[str, str] = {
    "blue-dream": "Blue Dream",
    "bubba-kush": "Bubba Kush",
    "chemdog-91": "Chemdog 91",
    "northern-lights": "Northern Lights",
    "purple-haze": "Purple Haze",
    "zkittlez": "Zkittlez",
    "blockhead": "Blockhead",
    "nl5": "Northern Lights #5",
}


def clean_summary(s: str | None) -> str | None:
    if not s:
        return s
    out = s.strip()
    out = re.sub(
        r"^#{1,6}\s+(?:Key Takeaways|Overview|Summary|Description|Introduction|About)\b[:\s-]*",
        "",
        out,
        flags=re.I,
    )
    out = re.sub(r"^#{1,6}\s+", "", out)
    out = re.sub(r"^Summary:\s*", "", out, flags=re.I)
    return re.sub(r"\s+", " ", out).strip()


def run_hygiene() -> dict[str, int]:
    counts = {
        "duplicates_merged": 0,
        "junk_strains_removed": 0,
        "obs_quarantined": 0,
        "obs_restored": 0,
        "names_fixed": 0,
        "summaries_cleaned": 0,
        "bad_sources_removed": 0,
    }

    with kb.connect() as conn:
        # 1. Remove incorrect Chem D aliases from generic Chemdawg.
        row = conn.execute(
            "SELECT aliases_json FROM strains WHERE slug='chemdawg'"
        ).fetchone()
        if row and row["aliases_json"]:
            aliases = [
                a
                for a in json.loads(row["aliases_json"])
                if a not in ("chem-d", "chemdawg-d")
            ]
            conn.execute(
                "UPDATE strains SET aliases_json=? WHERE slug='chemdawg'",
                (json.dumps(sorted(set(aliases))) if aliases else None,),
            )

        # 2. Collapse duplicate strain rows into canonical strain + alias.
        for dup, canon in DUPLICATE_MERGES.items():
            dup_row = conn.execute(
                "SELECT * FROM strains WHERE slug=?", (dup,)
            ).fetchone()
            canon_row = conn.execute(
                "SELECT * FROM strains WHERE slug=?", (canon,)
            ).fetchone()
            if dup_row is None or canon_row is None:
                continue
            # Preserve any non-null summary/metadata from dup onto canon.
            for col in (
                "summary",
                "summary_source_url",
                "summary_source_title",
                "thc_range",
                "strain_type",
                "breeder",
            ):
                if not canon_row[col] and dup_row[col]:
                    conn.execute(
                        f"UPDATE strains SET {col}=? WHERE slug=?",
                        (dup_row[col], canon),
                    )
            existing_aliases = set(
                json.loads(canon_row["aliases_json"]) if canon_row["aliases_json"] else []
            )
            if dup_row["aliases_json"]:
                existing_aliases.update(json.loads(dup_row["aliases_json"]))
            existing_aliases.add(dup)
            existing_aliases.discard(canon)
            conn.execute(
                "UPDATE strains SET aliases_json=? WHERE slug=?",
                (json.dumps(sorted(existing_aliases)), canon),
            )
            conn.execute("DELETE FROM strains WHERE slug=?", (dup,))
            counts["duplicates_merged"] += 1

        # 3. Quarantine all observations & claims referencing junk nodes, then
        #    drop junk index rows from strains (raw evidence stays append-only).
        if JUNK_SLUGS:
            ph = ",".join("?" * len(JUNK_SLUGS))
            params = tuple(JUNK_SLUGS)
            c1 = conn.execute(
                f"UPDATE lineage_sources SET quarantined=1, quarantine_reason=NULL "
                f"WHERE quarantined=0 AND (child_slug IN ({ph}) OR parent_slug IN ({ph}))",
                params + params,
            )
            counts["obs_quarantined"] += c1.rowcount
            conn.execute(
                f"UPDATE claims SET quarantined=1, quarantine_reason=NULL "
                f"WHERE quarantined=0 AND child_slug IN ({ph})",
                params,
            )
            # Also quarantine claims whose source_url backed a quarantined parent
            conn.execute(
                "UPDATE claims SET quarantined=1, quarantine_reason=NULL "
                "WHERE type='LINEAGE' AND quarantined=0 AND EXISTS ("
                "  SELECT 1 FROM lineage_sources ls "
                "  WHERE ls.child_slug=claims.child_slug "
                "    AND ls.source_url=claims.source_url "
                "    AND ls.quarantined=1 AND ls.quarantine_reason IS NULL)"
            )
            c_del = conn.execute(
                f"DELETE FROM strains WHERE slug IN ({ph})", params
            )
            counts["junk_strains_removed"] += c_del.rowcount

        # 4. Quarantine specific proven inverted/negated/polluted edges.
        for child, parent in BAD_EDGE_PAIRS:
            c = conn.execute(
                "UPDATE lineage_sources SET quarantined=1, quarantine_reason=NULL "
                "WHERE child_slug=? AND parent_slug=? AND quarantined=0",
                (child, parent),
            )
            counts["obs_quarantined"] += c.rowcount
            conn.execute(
                "UPDATE claims SET quarantined=1, quarantine_reason=NULL "
                "WHERE child_slug=? AND type='LINEAGE' AND quarantined=0 "
                "AND source_url IN ("
                "  SELECT source_url FROM lineage_sources "
                "  WHERE child_slug=? AND parent_slug=? AND quarantined=1"
                ")",
                (child, child, parent),
            )

        # Quarantine Cannoptikum's negated Cinderella 99 observation specifically.
        c_neg = conn.execute(
            "UPDATE lineage_sources SET quarantined=1, quarantine_reason=NULL "
            "WHERE child_slug='cinderella-99' AND parent_slug='jack-herer' "
            "AND source_url LIKE '%cannoptikum%' AND quarantined=0"
        )
        counts["obs_quarantined"] += c_neg.rowcount
        conn.execute(
            "UPDATE claims SET quarantined=1, quarantine_reason=NULL "
            "WHERE child_slug='cinderella-99' AND source_url LIKE '%cannoptikum%'"
        )

        # Quarantine half-broken orphan partner rows on black-cherry-punch whose
        # co-parent from the exact same URL was a malformed parse (black / of-purple-punch / cherry-pie).
        c_bcp = conn.execute(
            "UPDATE lineage_sources SET quarantined=1, quarantine_reason=NULL "
            "WHERE child_slug='black-cherry-punch' AND quarantined=0 "
            "AND source_url IN ("
            "  SELECT source_url FROM lineage_sources "
            "  WHERE child_slug='black-cherry-punch' AND quarantined=1"
            ")"
        )
        counts["obs_quarantined"] += c_bcp.rowcount

        # Quarantine obvious scraped prose/HTML-fusion entries in pending queue.
        if JUNK_PENDING_PARENTS:
            ph = ",".join("?" * len(JUNK_PENDING_PARENTS))
            c_jp = conn.execute(
                f"UPDATE lineage_sources SET quarantined=1, quarantine_reason=NULL "
                f"WHERE parent_slug IN ({ph}) AND quarantine_reason='UNRESOLVED_PARENT'",
                tuple(JUNK_PENDING_PARENTS),
            )
            counts["obs_quarantined"] += c_jp.rowcount

        # 5. Restore over-quarantined genuine observations identified by audit:
        #    (a) Triangle Kush <- Emerald Triangle (seedfinder + thcdesign)
        c_tk = conn.execute(
            "UPDATE lineage_sources SET quarantined=0, quarantine_reason='HUMAN_APPROVED' "
            "WHERE child_slug IN ('triangle-kush', 'trianglekush') "
            "AND parent_slug='emerald-triangle' AND quarantined=1"
        )
        counts["obs_restored"] += c_tk.rowcount
        #    (b) Zkittlez <- Grapefruit (allbud cannabis co-parent; materialize Grapefruit)
        c_zk = conn.execute(
            "UPDATE lineage_sources SET quarantined=0, quarantine_reason='HUMAN_APPROVED' "
            "WHERE child_slug='zkittlez' AND parent_slug='grapefruit' AND quarantined=1"
        )
        if c_zk.rowcount > 0:
            counts["obs_restored"] += c_zk.rowcount
            kb.upsert_strain(conn, "Grapefruit", origin="resolved")
            conn.execute(
                "UPDATE claims SET quarantined=0, quarantine_reason='HUMAN_APPROVED' "
                "WHERE child_slug='zkittlez' AND source_url LIKE '%allbud%'"
            )

        # 6. Fix lowercase display names & strip raw Markdown/Summary prefixes.
        for slug, clean_name in DISPLAY_NAME_FIXES.items():
            c_n = conn.execute(
                "UPDATE strains SET name=? WHERE slug=? AND name <> ?",
                (clean_name, slug, clean_name),
            )
            counts["names_fixed"] += c_n.rowcount
        for r in conn.execute("SELECT slug, summary FROM strains WHERE summary IS NOT NULL").fetchall():
            cleaned = clean_summary(r["summary"])
            if cleaned != r["summary"]:
                conn.execute(
                    "UPDATE strains SET summary=? WHERE slug=?", (cleaned, r["slug"])
                )
                counts["summaries_cleaned"] += 1

        # 7. Drop dead empty-host SearXNG redirector URLs & off-topic Wikipedia 'Runt*' pages.
        c_src = conn.execute(
            "DELETE FROM sources WHERE url LIKE 'http:///%' "
            "OR url IN ("
            "  'https://en.wikipedia.org/wiki/Runt',"
            "  'https://en.wikipedia.org/wiki/Runt_(2020_film)',"
            "  'https://en.wikipedia.org/wiki/Runt_(album)',"
            "  'https://en.wikipedia.org/wiki/Runtime_system',"
            "  'https://en.wikipedia.org/wiki/Runtown'"
            ")"
        )
        counts["bad_sources_removed"] += c_src.rowcount

        # 8. Re-derive every edge, tier, and confidence cleanly.
        kb.recompute(conn)

    return counts


if __name__ == "__main__":
    summary = run_hygiene()
    print("KB hygiene summary:", json.dumps(summary, indent=2))
    print("Updated KB stats:", json.dumps(kb.stats(), indent=2))
