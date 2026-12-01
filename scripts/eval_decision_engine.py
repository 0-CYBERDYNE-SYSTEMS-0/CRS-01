#!/usr/bin/env python
"""Shadow-eval the System One decision engine against the KB.

READ-ONLY. The KB is opened with SQLite's ``?mode=ro`` URI, so this script
cannot write a row even by accident (the KB file's size and mtime are
re-checked at the end and reported). It never calls the decision engine's
network adapters: the grader is forced to its deterministic fallback so the
numbers are reproducible offline. The *stored* verdicts (written by
whichever engine ran during research) are reported alongside for contrast.

Ground truth (a shadow label, not a truth): an observation is "good" (1)
when its parent name resolved to a real ``strains`` row, and "bad" (0)
when the parent is still unknown to the KB (the unresolved-parent gate is
exactly the assertion "this parent is not proven real"). System One's
``signal_score`` is then graded as a predictor of that outcome.

Reported:
  * ROC-AUC          — ranking quality of signal_score over the label
  * precision@0.80   — precision at the 0.8 threshold, with coverage
  * ECE              — expected calibration error (10 equal-width bins)
  * latency          — wall-clock of the in-memory grading pass + the
                       deterministic grader's synthetic ms/claim
  * quarantine view  — how well NOISE flags line up with human quarantine
                       (active vs quarantined rows, precision/recall, and
                       the lowest-scored rows)
  * distributions    — fresh (in-memory) and stored grade / relation_class
                       / decision_model

Usage:
    backend/.venv/bin/python scripts/eval_decision_engine.py
    CRS_KB_PATH=/path/to/kb.db backend/.venv/bin/python scripts/eval_decision_engine.py

Exit code is always 0 unless the KB cannot be opened — a thin sample is a
finding, not an error.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

from src.graph.kb import _DEFAULT_KB  # noqa: E402
from src.ingestion.research import decision_engine as de  # noqa: E402

THRESHOLD = 0.80
BINS = 10


def _kb_path() -> Path:
    return Path(os.environ.get("CRS_KB_PATH", str(_DEFAULT_KB)))


def _load_rows(path: Path) -> Tuple[List[Dict[str, Any]], bool]:
    """Load EVERY lineage observation (not only scored ones), joined with
    ``sources`` for title/engine/source_kind and ``strains`` for the display
    names. Read-only; returns (rows, has_stored_advisory)."""
    if not path.exists():
        raise SystemExit(f"KB not found: {path}")
    uri = f"file:{path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        ls_cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(lineage_sources)")
        }
        if not ls_cols:
            raise SystemExit("KB has no lineage_sources table yet")
        has_advisory = "signal_score" in ls_cols
        adv = (
            "ls.signal_score, ls.signal_grade, ls.relation_class, "
            "ls.decision_model, ls.echo_flag,"
            if has_advisory
            else "NULL AS signal_score, NULL AS signal_grade, "
            "NULL AS relation_class, NULL AS decision_model, NULL AS echo_flag,"
        )
        source_kind = (
            "s.source_kind AS source_kind,"
            if "source_kind" in {
                r["name"] for r in conn.execute("PRAGMA table_info(sources)")
            }
            else "NULL AS source_kind,"
        )
        rows = conn.execute(
            f"""
            SELECT ls.child_slug, ls.parent_slug, ls.source_url,
                   ls.source_title, ls.engine, ls.confidence, ls.excerpt,
                   ls.observed_at, ls.quarantined, ls.quarantine_reason,
                   {adv} {source_kind}
                   s.title AS joined_title,
                   cs.name AS child_name, ps.name AS parent_name,
                   CASE WHEN ps.slug IS NULL THEN 0 ELSE 1 END AS label
            FROM lineage_sources ls
            LEFT JOIN sources s ON s.url = ls.source_url
            LEFT JOIN strains cs ON cs.slug = ls.child_slug
            LEFT JOIN strains ps ON ps.slug = ls.parent_slug
            """
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows], has_advisory


def _build_claims(
    rows: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[List[Dict[str, Any]]]]:
    """Reconstruct each source's complete parent-set assertion before
    grading.

    ``lineage_sources`` holds one row per (child, parent, source), but the
    grader reasons about an *assertion* — a source's full parent set. Group
    rows by ``(child_slug, source_url)`` into a single claim (first parent
    → parent_a, second → parent_b, rest → extra_parents), grade THAT, then
    map the resulting verdict back onto every observation row it covers.
    Returns ``(claims, sources, claim_rows)`` where ``claim_rows[i]`` lists
    the rows backing ``claims[i]``. Never writes anything.
    """
    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
    order: List[Tuple[str, str]] = []
    for r in rows:
        key = (r["child_slug"], r["source_url"])
        g = grouped.get(key)
        if g is None:
            g = {"rows": [], "parents": []}
            grouped[key] = g
            order.append(key)
        g["rows"].append(r)
        parent = r.get("parent_name") or r["parent_slug"]
        if parent and parent not in g["parents"]:
            g["parents"].append(parent)

    claims: List[Dict[str, Any]] = []
    sources: List[Dict[str, Any]] = []
    claim_rows: List[List[Dict[str, Any]]] = []
    for key in order:
        g = grouped[key]
        group_rows = g["rows"]
        first = group_rows[0]
        child = first.get("child_name") or first["child_slug"]
        parents = g["parents"]
        title = first.get("joined_title") or first.get("source_title") or ""
        excerpt = first.get("excerpt") or ""
        claims.append(
            {
                "child": child,
                "parent_a": parents[0] if parents else "",
                "parent_b": parents[1] if len(parents) > 1 else "",
                "extra_parents": parents[2:],
                "source_url": first["source_url"],
                "source_title": title,
                "source_engine": first.get("engine") or "",
                "snippet_excerpt": excerpt,
                "confidence": first.get("confidence") or 0.5,
            }
        )
        claim_rows.append(group_rows)
        longest = max((r.get("excerpt") or "" for r in group_rows), key=len, default="")
        sources.append(
            {
                "url": first["source_url"],
                "title": title,
                "snippet": longest or excerpt,
                "source_kind": first.get("source_kind"),
            }
        )
    return claims, sources, claim_rows


def _roc_auc(labels: List[int], scores: List[float]) -> Optional[float]:
    """Rank-statistic AUC (ties share the average rank)."""
    positives = sum(labels)
    negatives = len(labels) - positives
    if positives == 0 or negatives == 0:
        return None
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    ranks = [0.0] * len(scores)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    pos_rank_sum = sum(r for r, l in zip(ranks, labels) if l == 1)
    return (pos_rank_sum - positives * (positives + 1) / 2.0) / (
        positives * negatives
    )


def _precision_at(
    labels: List[int], scores: List[float], threshold: float
) -> Tuple[Optional[float], int]:
    selected = [l for l, s in zip(labels, scores) if s >= threshold]
    if not selected:
        return None, 0
    return sum(selected) / len(selected), len(selected)


def _ece(labels: List[int], scores: List[float], bins: int = BINS) -> Optional[float]:
    if not labels:
        return None
    total = len(labels)
    error = 0.0
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        members = [
            (l, s)
            for l, s in zip(labels, scores)
            if (lo <= s < hi) or (b == bins - 1 and s == 1.0)
        ]
        if not members:
            continue
        conf = sum(s for _, s in members) / len(members)
        acc = sum(l for l, _ in members) / len(members)
        error += (len(members) / total) * abs(conf - acc)
    return error


def _distribution(rows: List[Dict[str, Any]], key: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        value = r.get(key)
        name = str(value) if value is not None else "(none)"
        out[name] = out.get(name, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def _fmt(value: Optional[float], places: int = 4) -> str:
    return "n/a" if value is None else f"{value:.{places}f}"


def _quarantine_report(rows: List[Dict[str, Any]], grades: List[str]) -> None:
    quarantined = [r for r in rows if r.get("quarantined")]
    active = [r for r in rows if not r.get("quarantined")]
    flagged = [
        (r, g) for r, g in zip(rows, grades) if str(g or "").upper() == "NOISE"
    ]
    tp = sum(1 for r, _ in flagged if r.get("quarantined"))
    fp = len(flagged) - tp
    fn = len(quarantined) - tp
    precision = tp / (tp + fp) if (tp + fp) else None
    recall = tp / (tp + fn) if (tp + fn) else None

    print("human quarantine view:")
    print(f"  active rows:        {len(active)}")
    print(f"  quarantined rows:   {len(quarantined)}")
    print(f"  engine NOISE flags: {len(flagged)}")
    print(
        f"  NOISE predicts quarantine: precision {_fmt(precision)}  "
        f"recall {_fmt(recall)}  (TP {tp} / FP {fp} / FN {fn})"
    )

    ranked = sorted(
        zip(rows, grades),
        key=lambda pair: (
            de.grade_rank(pair[1]),
            float(pair[0].get("fresh_score") or 0.0),
        ),
    )
    print("  lowest-graded observations:")
    for r, g in ranked[:10]:
        reason = r.get("quarantine_reason") or ""
        flag = "QUARANTINED" if r.get("quarantined") else "active"
        label = "resolved" if r.get("label") else "unresolved"
        print(
            f"    [{g or '-'}] {r['child_slug']} ← {r['parent_slug']}  "
            f"({flag}, parent {label}{', ' + reason if reason else ''})"
        )


def main() -> int:
    path = _kb_path()
    print("CRS-01 System One — shadow eval (READ-ONLY)")
    print(f"KB:     {path}")
    print(f"Engine: {'enabled' if de.decision_enabled() else 'disabled (deterministic)'}")
    print(f"Model:  {de.decision_model_name()}")
    grader = de.decision_model_name()
    print(f"Grader: deterministic fallback (offline, reproducible; configured model={grader})")
    print()

    before = None
    try:
        stat = path.stat()
        before = (stat.st_size, stat.st_mtime_ns)
    except OSError:
        before = None

    rows, has_advisory = _load_rows(path)
    if not rows:
        print("No raw observations in the KB yet — nothing to grade.")
        return 0
    if not has_advisory:
        print("This KB predates Issue #9: lineage_sources has no stored advisory")
        print("columns, so only the in-memory grading is shown. The columns are")
        print("added idempotently on the next research write (kb._ensure_columns);")
        print("no migration step and no KB rewrite is needed.")
        print()

    claims, sources, claim_rows = _build_claims(rows)

    # Run the engine IN MEMORY: echo clusters first (grades want them), then
    # evaluate_claims, which mutates each claim dict in place. Force the
    # deterministic adapter so the pass is offline and reproducible.
    original_resolve = de.resolve_adapter
    de.resolve_adapter = lambda: None  # type: ignore[assignment]
    try:
        clusters = de.detect_echo_urls(sources)
        echo_urls = de.echo_url_set(clusters)
        started = time.perf_counter()
        de.evaluate_claims(claims, sources=sources, echo_urls=echo_urls)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
    finally:
        de.resolve_adapter = original_resolve  # type: ignore[assignment]

    # Map each reconstructed assertion's verdict back onto every raw
    # observation row it covers, so the per-row metrics below stay aligned.
    for c, group_rows in zip(claims, claim_rows):
        for r in group_rows:
            r["fresh_score"] = float(c.get("signal_score") or 0.0)
            r["fresh_grade"] = c.get("signal_grade")
            r["fresh_relation"] = c.get("relation_class")
            r["fresh_model"] = c.get("decision_model")
            r["fresh_echo"] = bool(c.get("echo_flag"))

    grades = [str(r.get("fresh_grade") or "") for r in rows]

    print("in-memory grade (deterministic, all raw observations):")
    print(f"rows scored:      {len(rows)}")
    scores = [r["fresh_score"] for r in rows]
    labels = [int(r["label"]) for r in rows]
    auc = _roc_auc(labels, scores)
    prec, selected = _precision_at(labels, scores, THRESHOLD)
    ece = _ece(labels, scores)

    base_rate = sum(labels) / len(labels)
    print(f"positive rate:    {base_rate:.3f}  ({sum(labels)} resolved parents)")
    print(f"ROC-AUC:          {_fmt(auc)}")
    print(
        f"precision@{THRESHOLD:.2f}:  {_fmt(prec)}  "
        f"(covers {selected}/{len(rows)} rows)"
    )
    print(f"ECE ({BINS} bins):     {_fmt(ece)}")
    if auc is not None:
        if auc >= 0.80:
            verdict = "strong — scores rank resolved parents well"
        elif auc >= 0.60:
            verdict = "modest — advisory value only"
        else:
            verdict = "weak — treat grades as decoration, never as evidence"
        print(f"verdict:          {verdict}")
    print()

    print("latency:")
    latency = de.benchmark_latency(max(50, len(rows)))
    print(
        f"  deterministic grader: {latency['mean_ms']:.4f} ms/claim over "
        f"{latency['samples']} synthetic claims"
    )
    print(f"  in-memory pass:       {elapsed_ms:.3f} ms over {len(rows)} real rows")
    print()

    _quarantine_report(rows, grades)
    print()

    print("fresh signal_grade distribution (in-memory):")
    for grade, count in _distribution(rows, "fresh_grade").items():
        print(f"  {grade:8} {count}")
    print("fresh relation_class distribution:")
    for cls, count in _distribution(rows, "fresh_relation").items():
        print(f"  {cls:20} {count}")
    print("fresh decision_model distribution:")
    for model, count in _distribution(rows, "fresh_model").items():
        print(f"  {model:20} {count}")
    echo = sum(1 for r in rows if r["fresh_echo"])
    print(f"echo-flagged rows: {echo}/{len(rows)}")

    if has_advisory:
        print()
        print("stored signal_grade distribution (what research recorded):")
        for grade, count in _distribution(rows, "signal_grade").items():
            print(f"  {grade:8} {count}")

    if before is not None:
        try:
            after_stat = path.stat()
            after = (after_stat.st_size, after_stat.st_mtime_ns)
            print()
            print(f"KB unchanged: {'yes' if after == before else 'NO — investigate'}")
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
