"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import {
  fetchEdgeEvidence,
  quarantineObservation,
  submitResearch,
  submitStrainReview,
} from "@/lib/api-client";
import { formatDate, relativeTime } from "@/lib/time";
import {
  CURATABLE_TIERS,
  TRUST_TIER_META,
  cleanSummaryText,
  getSourceKindLabel,
  getTrustTierColor,
  getTrustTierLabel,
  isPrimaryHistorySource,
  isSafeHttpUrl,
  sourceDomain,
  subjectHasLineage,
  type TrustTier,
  type NeighborhoodResponse,
  type NeighborhoodNode,
  type LineageClaim,
  type EvidenceResponse,
  type PendingParentEntry,
} from "@/lib/types";
import ConflictsPanel from "@/components/ConflictsPanel";
import {
  computeWheelData,
  confidenceToRadius,
  WHEEL_CX,
  WHEEL_CY,
} from "@/components/GraphCanvas";

// =============================================================================
// ReportView — the research dossier as a full-width dark botanical sheet.
// Dark mode only (AGENTS.md): deep moss desk, botanical folio surface, EB
// Garamond editorial typography, server-aligned stats and conflicts, and full
// per-observation quarantine/restore provenance.
// =============================================================================

// Dark botanical dossier tokens — no tier hexes hardcoded here; all four tier
// colors flow exclusively through TRUST_TIER_META / getTrustTierColor.
const DESK = "#0B1E16";
const PAPER = "#12241B";
const CARD_BG = "#183024";
const PAPER_EDGE = "#2A4A3A";
const INK = "#EDE6D8";
const INK_SOFT = "#D3CFC2";
const INK_MUTED = "#8B9A8E";
const INK_FAINT = "#6B7E71";
const GOLD_DIM = "#C9A13B";
const TEAL = TRUST_TIER_META.COMMUNITY_CONSENSUS.color;
const ACCENT = TRUST_TIER_META.VERIFIED.color;
const DANGER = TRUST_TIER_META.CONTRADICTED.color;

const SERIF = "var(--font-eb-garamond), 'EB Garamond', Georgia, serif";
const SANS = "var(--font-inter), Inter, sans-serif";

// ── Mini wheel preview (non-interactive; click returns to the graph) ──
function MiniWheel({
  response,
  onClick,
}: {
  response: NeighborhoodResponse;
  onClick: () => void;
}) {
  const { placements, bounds } = computeWheelData(response, false);
  const centerNode = response.nodes.find((n) => n.id === response.center_node_id);
  const centerLabel = centerNode?.data.name ?? centerNode?.label ?? response.slug;
  const centerColor = getTrustTierColor(centerNode?.data.trust_tier as TrustTier);

  return (
    <button
      type="button"
      onClick={onClick}
      title="Open the interactive graph"
      className="group block w-full cursor-pointer rounded-xl border p-3 text-left transition-shadow hover:shadow-lg"
      style={{ borderColor: PAPER_EDGE, background: CARD_BG }}
    >
      <svg
        viewBox={`${bounds.x} ${bounds.y} ${bounds.width} ${bounds.height}`}
        preserveAspectRatio="xMidYMid meet"
        style={{ width: "100%", display: "block" }}
      >
        {[0.4, 0.6, 0.8, 1.0].map((v) => (
          <circle
            key={v}
            cx={WHEEL_CX} cy={WHEEL_CY}
            r={confidenceToRadius(v)}
            fill="none"
            stroke={PAPER_EDGE}
            strokeOpacity={0.65}
            strokeDasharray="1 4"
          />
        ))}
        {Array.from(placements.entries()).map(([id, p]) => {
          const node = response.nodes.find((n) => n.id === id);
          if (!node) return null;
          const color = getTrustTierColor(node.data.trust_tier);
          return (
            <g key={id}>
              <line x1={WHEEL_CX} y1={WHEEL_CY} x2={p.x} y2={p.y} stroke={color} strokeWidth={1.6} strokeOpacity={0.55} />
              <rect
                x={p.x - 10} y={p.y - 6}
                width={20} height={12} rx={3.5}
                fill={PAPER} stroke={color} strokeWidth={1.6}
              />
            </g>
          );
        })}
        <circle cx={WHEEL_CX} cy={WHEEL_CY} r={46} fill={PAPER} stroke={centerColor} strokeWidth={1.8} />
        <circle cx={WHEEL_CX} cy={WHEEL_CY} r={46} fill={`${centerColor}1A`} />
        <text x={WHEEL_CX} y={WHEEL_CY - 8} textAnchor="middle" fontFamily={SANS} fontSize={10} letterSpacing="0.16em" fill={GOLD_DIM}>
          SUBJECT
        </text>
        <text x={WHEEL_CX} y={WHEEL_CY + 14} textAnchor="middle" fontFamily={SERIF} fontSize={19} fontStyle="italic" fill={INK}>
          {centerLabel.length > 14 ? centerLabel.slice(0, 13) + "…" : centerLabel}
        </text>
      </svg>
      <div
        className="mt-1 text-center text-[9px] uppercase tracking-[0.18em] transition-colors group-hover:text-[var(--text-primary)]"
        style={{ color: INK_MUTED, fontFamily: SANS }}
      >
        Open interactive graph →
      </div>
    </button>
  );
}

function TierChip({ tier }: { tier?: TrustTier }) {
  if (!tier) return null;
  const color = getTrustTierColor(tier);
  return (
    <span
      className="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[9px] font-medium uppercase tracking-[0.08em]"
      style={{ color, borderColor: `${color}88`, fontFamily: SANS }}
    >
      <span className="h-1.5 w-1.5 rounded-full" style={{ background: color }} aria-hidden />
      {getTrustTierLabel(tier)}
    </span>
  );
}

/** Gold provenance badge — this tier was set by a human curator, and the
 * note (if any) is the attribution. Never rendered for machine verdicts. */
function CuratedBadge({ note, tier }: { note?: string | null; tier?: TrustTier | null }) {
  const tooltip = note
    ? `Curated by a human: ${note}`
    : "Trust tier set by human curation";
  return (
    <span
      title={tooltip}
      className="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[9px] font-medium uppercase tracking-[0.08em]"
      style={{ color: ACCENT, borderColor: `${ACCENT}88`, fontFamily: SANS }}
    >
      <span className="h-1.5 w-1.5 rounded-full" style={{ background: ACCENT }} aria-hidden />
      Curated{tier ? ` · ${getTrustTierLabel(tier)}` : ""}
    </span>
  );
}

/** The human tier-override control. Honest by construction: whatever a
 * curator picks is stamped with origin='curated' server-side, so the badge
 * above always discloses it was a human decision. */
function CurateControl({
  slug,
  displayName,
  currentTier,
  isCurated,
  onDataChanged,
}: {
  slug: string;
  displayName: string;
  currentTier: TrustTier;
  isCurated: boolean;
  onDataChanged?: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [tier, setTier] = useState<string>(isCurated ? "" : "VERIFIED");
  const [note, setNote] = useState("");
  const [applying, setApplying] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setTier(isCurated ? "" : "VERIFIED");
  }, [isCurated, slug]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setOpen(false);
      }
    };
    const onPointerDown = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onPointerDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      document.removeEventListener("mousedown", onPointerDown);
    };
  }, [open]);

  const handleApply = async () => {
    setApplying(true);
    setError(null);
    try {
      await submitStrainReview(
        slug,
        tier === "" ? null : (tier as TrustTier),
        note.trim()
      );
      setNote("");
      setOpen(false);
      onDataChanged?.();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : "Review failed");
    } finally {
      setApplying(false);
    }
  };

  return (
    <div ref={containerRef} className="relative" style={{ fontFamily: SANS }}>
      <button
        type="button"
        onClick={() => {
          setError(null);
          setOpen((v) => !v);
        }}
        aria-expanded={open}
        aria-haspopup="dialog"
        className="cursor-pointer select-none rounded-lg border px-3 py-1.5 text-[9.5px] uppercase tracking-[0.14em] transition-colors hover:border-[var(--accent)] hover:text-[var(--text-primary)]"
        style={{
          borderColor: open ? ACCENT : PAPER_EDGE,
          color: open ? INK : INK_MUTED,
          background: "transparent",
        }}
      >
        {open ? "▾ Curate" : "▸ Curate"}
      </button>
      {open && (
        <>
          <div
            className="fixed inset-0 z-40 bg-black/50 sm:hidden"
            onClick={() => setOpen(false)}
            aria-hidden
          />
          <div
            role="dialog"
            aria-label={`Human review of ${displayName}`}
            className="fixed inset-x-4 top-20 z-50 mx-auto max-w-[340px] rounded-xl border p-3.5 shadow-2xl sm:absolute sm:inset-x-auto sm:left-0 sm:top-full sm:mx-0 sm:mt-1.5 sm:w-[290px]"
            style={{ background: CARD_BG, borderColor: PAPER_EDGE }}
          >
            <div className="mb-2 flex items-center justify-between gap-2">
              <div className="truncate text-[8.5px] uppercase tracking-[0.14em]" style={{ color: INK_FAINT }}>
                Human review of {displayName}
              </div>
              <button
                type="button"
                onClick={() => setOpen(false)}
                aria-label="Close curate menu"
                className="cursor-pointer rounded px-1.5 py-0.5 text-[11px] hover:opacity-80"
                style={{ color: INK_MUTED, background: "transparent", border: "none" }}
              >
                ✕
              </button>
            </div>
            <select
              value={tier}
              onChange={(e) => {
                setTier(e.target.value);
                setError(null);
              }}
              className="mb-2 w-full cursor-pointer rounded-md border px-2 py-1.5 text-[11px]"
              style={{ borderColor: PAPER_EDGE, color: INK, background: PAPER }}
            >
              {isCurated && (
                <option value="">Clear review — re-derive from evidence</option>
              )}
              {CURATABLE_TIERS.map((t) => (
                <option key={t} value={t}>
                  {getTrustTierLabel(t)}
                  {t === "VERIFIED" ? " (human-verified)" : ""}
                </option>
              ))}
            </select>
            <textarea
              value={note}
              onChange={(e) => setNote(e.target.value)}
              maxLength={2000}
              rows={2}
              placeholder="Why? Shown as the curation provenance."
              className="mb-2 w-full resize-none rounded-md border px-2 py-1.5 text-[11px] placeholder:text-[var(--text-faint)]"
              style={{ borderColor: PAPER_EDGE, color: INK, background: PAPER }}
            />
            <button
              type="button"
              onClick={handleApply}
              disabled={
                applying ||
                (tier === "" && !isCurated) ||
                (tier !== "" && isCurated && tier === currentTier && !note.trim())
              }
              className="w-full cursor-pointer rounded-md px-2 py-1.5 text-[9.5px] font-semibold uppercase tracking-[0.12em] transition-opacity disabled:cursor-not-allowed disabled:opacity-50"
              style={{ background: ACCENT, color: "#0F2A1F", border: "none" }}
            >
              {applying ? "Applying…" : tier === "" ? "Clear review" : "Apply review"}
            </button>
            {error && (
              <div className="mt-1.5 text-[10px]" style={{ color: DANGER }}>
                {error}
              </div>
            )}
            <div className="mt-2 text-[9px] leading-relaxed" style={{ color: INK_FAINT }}>
              VERIFIED exists only here — it is never assigned automatically.
              Contradicted is data-derived and cannot be hand-picked.
            </div>
          </div>
        </>
      )}
    </div>
  );
}

// =============================================================================
// Lineage parsing & display helpers.
// ALL grouping here is display-layer only: the API payload keeps every claim
// row (raw evidence is append-only), and nothing is deduplicated at the data
// layer — near-identical assertions are collapsed visually into one account.
// =============================================================================

const LEADING_CONNECTOR_RE = /^(?:as|of|from|by|and|the|a|an)\s+/i;
const TRAILING_JUNK_RE = /\s+(?:genetics|phenotypes?|strain|strains|cross|crosses|breeding|lineage)\.?$/i;

/** Strip leading connector words ("as OG Kush") and trailing junk words
 * ("OG Kush genetics") so sloppy claim values group with their clean twins. */
function cleanParentToken(token: string): string {
  let s = token.trim();
  for (;;) {
    const next = s.replace(LEADING_CONNECTOR_RE, "").replace(TRAILING_JUNK_RE, "");
    if (next === s) break;
    s = next;
  }
  return s.trim();
}

/** Case/space/hyphen-insensitive key for matching names. */
function normKey(s: string): string {
  return s.trim().toLowerCase().replace(/[\s_]+/g, "-").replace(/-+/g, "-");
}

/** Parse "child = parent × parent" (the LINEAGE claim value shape). Values
 * too malformed to split return null and fall through to the
 * "Other recorded assertions" list — demoted, never hidden. */
function parseLineageValue(value: unknown): { child: string; parents: string[] } | null {
  const raw = String(value ?? "").trim();
  const eq = raw.indexOf("=");
  if (eq < 0) return null;
  const child = cleanParentToken(raw.slice(0, eq));
  const parents = raw
    .slice(eq + 1)
    .split("×")
    .map(cleanParentToken)
    .filter((p) => p.length > 0);
  if (parents.length === 0) return null;
  return { child, parents };
}

export interface LineageGroup {
  key: string;
  child: string;
  parents: string[];
  /** Cleaned display form: "child = A × B". */
  assertion: string;
  claims: NeighborhoodNode[];
  /** Distinct non-empty source URLs across the group's claims. */
  sourceUrls: string[];
  /** Representative claim: longest excerpt, then highest confidence. */
  best: NeighborhoodNode;
}

function groupKey(child: string, parents: string[]): string {
  // UNORDERED tuple — "A × B" and "B × A" are one assertion.
  return `${normKey(child)}::${parents.map(normKey).sort().join("§")}`;
}

function groupLineageClaims(
  claims: NeighborhoodNode[],
  aliasDisplayMap: Map<string, string>
): {
  groups: LineageGroup[];
  malformed: NeighborhoodNode[];
} {
  const canonicalize = (token: string): string =>
    aliasDisplayMap.get(normKey(token)) ?? token;
  const byKey = new Map<string, LineageGroup>();
  const malformed: NeighborhoodNode[] = [];
  for (const c of claims) {
    const parsed = parseLineageValue(c.data.value ?? c.label);
    if (!parsed) {
      malformed.push(c);
      continue;
    }
    const childDisplay = canonicalize(parsed.child);
    const parentDisplays = Array.from(
      new Set(parsed.parents.map(canonicalize))
    );
    const key = groupKey(childDisplay, parentDisplays);
    const existing = byKey.get(key);
    if (existing) {
      existing.claims.push(c);
    } else {
      byKey.set(key, {
        key,
        child: childDisplay,
        parents: parentDisplays,
        assertion: `${childDisplay ? `${childDisplay} = ` : ""}${parentDisplays.join(" × ")}`,
        claims: [c],
        sourceUrls: [],
        best: c,
      });
    }
  }
  const groups = Array.from(byKey.values());
  for (const g of groups) {
    const seen = new Set<string>();
    g.sourceUrls = g.claims
      .map((c) => String((c.data.source_url as string) || ""))
      .filter((u) => {
        if (!u || seen.has(u)) return false;
        seen.add(u);
        return true;
      });
    g.best = [...g.claims].sort((a, b) => {
      const ea = String((a.data.excerpt as string) || "").length;
      const eb = String((b.data.excerpt as string) || "").length;
      if (eb !== ea) return eb - ea;
      const ca = a.data.confidence ?? 0;
      const cb = b.data.confidence ?? 0;
      if (cb !== ca) return cb - ca;
      return String(a.id).localeCompare(String(b.id));
    })[0];
  }
  return { groups, malformed };
}

/** Word-boundary excerpt trim with a typographic ellipsis where cut —
 * never mid-word, never rewritten. */
function trimExcerpt(text: unknown, max = 220): string {
  const t = String(text ?? "").replace(/\s+/g, " ").trim();
  if (t.length <= max) return t;
  const cut = t.slice(0, max);
  const sp = cut.lastIndexOf(" ");
  return `${(sp > 0 ? cut.slice(0, sp) : cut).replace(/[,;:.\s]+$/, "")}…`;
}

/** True when a parent token is a generic phrase rather than a strain name.
 * Strain names arrive capitalized from extraction (even landraces like
 * "Brazilian Sativa"); an all-lowercase multi-word token is a description
 * that leaked through ("together plants", "relevant characteristics").
 * Display-level only — such groups are demoted, never deleted. */
function isGenericParentPhrase(parent: string): boolean {
  const words = parent.trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return false;
  return words.every((w) => !/^[A-Z0-9]/.test(w));
}

/** Label for provider pseudo-URLs (tavily://answer/…) — rendered as plain
 * muted text, never as a clickable link. Null for real http(s) URLs. */
function providerLabel(url: string): string | null {
  const m = url.match(/^([a-z][a-z0-9+.-]*):/i);
  if (!m) return null;
  const scheme = m[1].toLowerCase();
  if (scheme === "http" || scheme === "https") return null;
  return `Provider answer · ${scheme.charAt(0).toUpperCase()}${scheme.slice(1)}`;
}

// ── Provenance cards — one per distinct assertion group ──────────────

/** One distinct source behind a card, carrying that source's OWN provenance. */
interface ProvenanceSource {
  url: string;
  title: string;
  waybackUrl: string;
  sourceKind: string | null;
  authorHandle: string | null;
  publishedAt: string | null;
}

interface ProvenanceCard {
  key: string;
  type: string;
  sourceCount: number;
  assertion: string;
  excerpt: string;
  tier?: TrustTier;
  confidence: number;
  // One row per distinct source URL, in first-seen order.
  sources: ProvenanceSource[];
}

/** Group the raw claims behind a card into one provenance row per distinct
 * source URL, so a multi-source assertion never shows one source's kind,
 * author, or date as if it described the whole group. Fields merge first-wins
 * across claims sharing a URL; absent stays null and is simply omitted —
 * never rendered as "Unknown". */
function cardSources(claims: NeighborhoodNode[]): ProvenanceSource[] {
  const order: string[] = [];
  const byUrl = new Map<string, ProvenanceSource>();
  for (const c of claims) {
    const url = String((c.data.source_url as string) || "").trim();
    if (!url) continue;
    let entry = byUrl.get(url);
    if (!entry) {
      entry = {
        url,
        title: "",
        waybackUrl: "",
        sourceKind: null,
        authorHandle: null,
        publishedAt: null,
      };
      byUrl.set(url, entry);
      order.push(url);
    }
    if (!entry.title) entry.title = String((c.data.source_title as string) || "").trim();
    if (!entry.sourceKind && c.data.source_kind) entry.sourceKind = String(c.data.source_kind);
    if (!entry.authorHandle && c.data.author_handle) entry.authorHandle = String(c.data.author_handle);
    if (!entry.publishedAt && c.data.published_at) entry.publishedAt = String(c.data.published_at);
    const wayback = String((c.data.wayback_url as string) || "").trim();
    if (!entry.waybackUrl && wayback && wayback !== url) entry.waybackUrl = wayback;
  }
  return order.map((u) => byUrl.get(u) as ProvenanceSource);
}

function ProvenanceCardView({ card, index }: { card: ProvenanceCard; index: number }) {
  const httpSources = card.sources.filter((s) => isSafeHttpUrl(s.url));
  const providerSources = card.sources.filter((s) => !isSafeHttpUrl(s.url));
  const shown = httpSources.slice(0, 3);
  const rest = httpSources.slice(3);

  // Each source renders with its OWN kind chip, attribution, and archive copy
  // — one source's provenance never stands in for the whole group — and only
  // an HTTP(S) URL ever becomes a link.
  const renderSource = (s: ProvenanceSource) => {
    const kindLabel = getSourceKindLabel(s.sourceKind);
    const primaryHistory = isPrimaryHistorySource(s.sourceKind);
    return (
      <div key={s.url} className="flex flex-col gap-0.5">
        {isSafeHttpUrl(s.url) ? (
          <a
            href={s.url}
            target="_blank"
            rel="noopener noreferrer"
            className="break-all text-[11.5px] underline underline-offset-2 hover:opacity-80"
            style={{ color: GOLD_DIM, fontFamily: SANS }}
          >
            {s.title ? `${sourceDomain(s.url)} — ${trimExcerpt(s.title, 60)}` : sourceDomain(s.url)}
          </a>
        ) : (
          <span className="break-all text-[11.5px]" style={{ color: INK_MUTED, fontFamily: SANS }}>
            {providerLabel(s.url) ?? s.url}
          </span>
        )}
        {(kindLabel || s.authorHandle || s.publishedAt) && (
          <div className="flex flex-wrap items-center gap-2">
            {kindLabel && (
              <span
                className="rounded border px-1.5 py-0.5 text-[8px] uppercase tracking-[0.06em]"
                style={{
                  color: primaryHistory ? INK_SOFT : INK_FAINT,
                  borderColor: PAPER_EDGE,
                  fontFamily: SANS,
                }}
                title="How this source was classified"
              >
                {kindLabel}
              </span>
            )}
            {(s.authorHandle || s.publishedAt) && (
              <span className="text-[9.5px]" style={{ color: INK_FAINT, fontFamily: SANS }}>
                {s.authorHandle ? `by ${s.authorHandle}` : ""}
                {s.authorHandle && s.publishedAt ? " · " : ""}
                {s.publishedAt ?? ""}
              </span>
            )}
          </div>
        )}
        {isSafeHttpUrl(s.waybackUrl) && s.waybackUrl !== s.url && (
          <a
            href={s.waybackUrl}
            target="_blank"
            rel="noopener noreferrer"
            title="Archived copy captured by the Wayback Machine"
            className="break-all text-[10px] underline underline-offset-2 hover:opacity-80"
            style={{ color: INK_FAINT, fontFamily: SANS }}
          >
            Archived copy ↗
          </a>
        )}
      </div>
    );
  };

  return (
    <article
      className="flex flex-col rounded-xl border p-5"
      style={{ borderColor: PAPER_EDGE, background: CARD_BG }}
    >
      <div className="mb-2.5 flex items-center justify-between gap-3">
        <span className="text-[9px] uppercase tracking-[0.14em]" style={{ color: INK_FAINT, fontFamily: SANS }}>
          {card.type}
          {card.sourceCount > 1 ? ` · ${card.sourceCount} sources` : ""} · № {index + 1}
        </span>
        <span className="flex items-center gap-2">
          <TierChip tier={card.tier} />
          <span className="text-[10.5px] tabular-nums" style={{ color: INK_MUTED, fontFamily: SANS }}>
            {Math.round(card.confidence * 100)}%
          </span>
        </span>
      </div>
      <div className="mb-3" style={{ fontFamily: SERIF, fontSize: 18, lineHeight: 1.35, color: INK }}>
        {card.assertion}
      </div>
      {card.excerpt && (
        <blockquote
          className="mb-3 border-l-2 pl-3 text-[12.5px] italic leading-relaxed"
          style={{ borderColor: PAPER_EDGE, color: INK_MUTED, fontFamily: SERIF }}
        >
          “{card.excerpt}”
        </blockquote>
      )}
      {card.sources.length === 0 ? (
        <span className="mt-auto text-[11px]" style={{ color: INK_FAINT, fontFamily: SANS }}>
          No source URL recorded
        </span>
      ) : (
        <div className="mt-auto flex flex-col gap-2">
          {shown.map(renderSource)}
          {rest.length > 0 && (
            <details>
              <summary
                className="cursor-pointer text-[10.5px] hover:opacity-80"
                style={{ color: INK_FAINT, fontFamily: SANS }}
              >
                +{rest.length} more source{rest.length === 1 ? "" : "s"}
              </summary>
              <div className="mt-1.5 flex flex-col gap-2">{rest.map(renderSource)}</div>
            </details>
          )}
          {providerSources.map(renderSource)}
        </div>
      )}
    </article>
  );
}

// =============================================================================
// The dossier
// =============================================================================

export default function ReportView({
  response,
  pendingForStrain = [],
  onBack,
  onExploreStrain,
  onOpenPending,
  onDataChanged,
}: {
  response: NeighborhoodResponse;
  pendingForStrain?: PendingParentEntry[];
  onBack: () => void;
  onExploreStrain?: (name: string) => void;
  onOpenPending?: (childSlug: string) => void;
  onDataChanged?: () => void;
}) {
  const [deepenClaims, setDeepenClaims] = useState<LineageClaim[] | null>(null);
  const [deepenError, setDeepenError] = useState<string | null>(null);
  const [deepenLlmError, setDeepenLlmError] = useState<string | null>(null);
  const [deepening, setDeepening] = useState(false);
  const [evidenceData, setEvidenceData] = useState<EvidenceResponse | null>(null);
  const [evidenceBusyKey, setEvidenceBusyKey] = useState<string | null>(null);
  const [evidenceError, setEvidenceError] = useState<string | null>(null);

  const loadEvidence = useCallback(() => {
    fetchEdgeEvidence(response.slug, { includeQuarantined: true })
      .then(setEvidenceData)
      .catch(() => setEvidenceData(null));
  }, [response.slug]);

  useEffect(() => {
    loadEvidence();
  }, [loadEvidence, response.cached_at]);

  const handleObservationQuarantine = async (
    childSlug: string,
    parentSlug: string,
    sourceUrl: string,
    quarantined: boolean
  ) => {
    if (
      quarantined &&
      !window.confirm(
        "Quarantine this observation? It stays on file but is excluded from all consensus math, and tiers re-derive without it."
      )
    ) {
      return;
    }
    const key = `${childSlug}|${parentSlug}|${sourceUrl}`;
    setEvidenceBusyKey(key);
    setEvidenceError(null);
    try {
      await quarantineObservation(childSlug, parentSlug, sourceUrl, quarantined);
      loadEvidence();
      onDataChanged?.();
    } catch (e: unknown) {
      setEvidenceError(
        e instanceof Error ? e.message : "Could not update observation"
      );
    } finally {
      setEvidenceBusyKey(null);
    }
  };

  const center = response.nodes.find((n) => n.id === response.center_node_id);
  const name = center?.data.name ?? center?.label ?? response.slug;
  const hasLineage = subjectHasLineage(response);
  const summary = cleanSummaryText((center?.data.summary as string) || "");
  const summarySourceUrl = String(
    (center?.data.summary_source_url as string | null | undefined) ?? ""
  ).trim();
  const summarySourceTitle = String(
    (center?.data.summary_source_title as string | null | undefined) ?? ""
  ).trim();
  const hasAttributedSummary = Boolean(summary && summarySourceUrl && isSafeHttpUrl(summarySourceUrl));

  // Profile line — only what the record actually contains.
  const propsData = (center?.data.props ?? {}) as Record<string, unknown>;
  const profileLine = ["type", "thc_range", "breeder"]
    .map((k) => (typeof propsData[k] === "string" ? (propsData[k] as string).trim() : ""))
    .filter(Boolean);

  const verified = response.stats.trust_distribution["VERIFIED"] ?? 0;
  const community = response.stats.trust_distribution["COMMUNITY_CONSENSUS"] ?? 0;
  const anecdotal = response.stats.trust_distribution["ANECDOTAL"] ?? 0;
  const contradicted = response.stats.trust_distribution["CONTRADICTED"] ?? 0;
  const subjectPct = Math.round((center?.data.confidence ?? 0) * 100);
  // Missing tier falls back to ANECDOTAL — never assert an unearned tier.
  const subjectTier = (center?.data.trust_tier as TrustTier) ?? "ANECDOTAL";
  const origin = ((center?.data.origin as string) || "researched").toUpperCase();
  const curatedNote = center?.data.curated_note as string | null | undefined;
  const curatedTier = center?.data.curated_tier as TrustTier | null | undefined;
  const isCurated = origin === "CURATED";

  const claimNodesRaw = response.nodes.filter((n) => n.type === "Claim");
  const engines = new Set<string>();
  let greenEdges = 0, amberEdges = 0, redEdges = 0;
  for (const e of response.edges) {
    const ag = (e.data as Record<string, unknown>)?.agreement || "single_source";
    if (ag === "multi_source") greenEdges++;
    else if (ag === "disagreement") redEdges++;
    else amberEdges++;
    const domains = (e.data as Record<string, unknown>)?.source_domains;
    if (Array.isArray(domains)) {
      for (const d of domains) engines.add(String(d));
    }
  }
  // Claim edges on a shallow neighborhood carry no source_domains, yet the
  // claims themselves cite URLs — count those hostnames too, so the dossier
  // never claims "0 domains" while quoting one.
  for (const c of claimNodesRaw) {
    const u = (c.data as Record<string, unknown>).source_url as string | undefined;
    if (u && /^https?:\/\//i.test(u)) {
      try {
        engines.add(new URL(u).hostname.replace(/^www\./, ""));
      } catch {
        /* unparseable URL — not a domain we claim */
      }
    }
  }
  const totalEdges = greenEdges + amberEdges + redEdges;
  // Use the backend's unified URL/domain counts (derived from the exact same
  // deduplicated URL set across edges + claims) so independentDomains <= sourcesConsulted
  // ALWAYS holds and matches SubjectRail.
  const independentDomains =
    response.stats.independent_domains ?? engines.size;
  const sourcesConsulted = Math.max(
    independentDomains,
    response.stats.sources_consulted ?? engines.size
  );

  // Build canonical alias→display map from KB strain nodes in the neighborhood
  // so spellings like "GSC" and "Girl Scout Cookies" group cleanly together.
  const aliasDisplayMap = new Map<string, string>();
  for (const n of response.nodes) {
    if (n.type !== "Strain") continue;
    const display = String(n.data.name ?? n.label ?? n.id);
    aliasDisplayMap.set(normKey(n.id), display);
    aliasDisplayMap.set(normKey(display), display);
    for (const a of (n.data.aliases as string[] | undefined) ?? []) {
      aliasDisplayMap.set(normKey(a), display);
    }
  }

  const claimNodes = claimNodesRaw;
  const lineageClaims = claimNodes.filter((c) => (c.data.type as string) === "LINEAGE");
  const otherClaims = claimNodes.filter((c) => (c.data.type as string) !== "LINEAGE");

  // Group alias-equivalent lineage assertions into distinct parent-set
  // accounts (display-layer only — the claims table is untouched).
  const { groups: allParsedGroups, malformed: malformedParsed } = groupLineageClaims(
    lineageClaims,
    aliasDisplayMap
  );
  // Display-level demotion: a group asserting a generic phrase where a
  // strain name should be (e.g. "together plants × relevant characteristics",
  // scraped from a crop-science article) stays on record but is not
  // presented as a parentage account.
  const junkGroups = allParsedGroups.filter((g) => g.parents.some(isGenericParentPhrase));
  const malformedLineage: NeighborhoodNode[] = [...malformedParsed];
  for (const g of junkGroups) {
    if (!malformedLineage.some((c) => c.id === g.best.id)) malformedLineage.push(g.best);
  }
  const parsedGroups = allParsedGroups.filter((g) => !junkGroups.includes(g));
  const subjectKeys = new Set([normKey(response.slug), normKey(name)]);
  const lineageGroups = [...parsedGroups].sort((a, b) => {
    const sa = subjectKeys.has(normKey(a.child)) ? 0 : 1;
    const sb = subjectKeys.has(normKey(b.child)) ? 0 : 1;
    if (sa !== sb) return sa - sb;
    if (b.claims.length !== a.claims.length) return b.claims.length - a.claims.length;
    return a.assertion.localeCompare(b.assertion);
  });
  const subjectGroups = lineageGroups
    .filter((g) => subjectKeys.has(normKey(g.child)))
    .sort((a, b) =>
      b.sourceUrls.length !== a.sourceUrls.length
        ? b.sourceUrls.length - a.sourceUrls.length
        : a.assertion.localeCompare(b.assertion)
    );
  // Subject rows speak the canonical display name, however the claim's
  // child field was cased when extracted ("gmo" → "GMO").
  for (const g of subjectGroups) g.assertion = `${name} = ${g.parents.join(" × ")}`;
  // Conflict authority is the BACKEND's derived agreement — never raw-string
  // spelling differences (a COMMUNITY_CONSENSUS strain cannot simultaneously
  // claim "conflicting accounts").
  const subjectDisagrees =
    subjectTier === "CONTRADICTED" ||
    response.edges.some(
      (e) =>
        e.type === "CHILD_OF" &&
        e.source === response.center_node_id &&
        e.data?.agreement === "disagreement"
    );
  const conflictingAccounts = subjectDisagrees;
  // Other strains' assertions stay on record but out of the subject's way —
  // the dossier is the subject's; neighbors collapse into one disclosure.
  const relatedGroups = lineageGroups.filter((g) => !subjectKeys.has(normKey(g.child)));

  // Map an edge agreement bucket to its display trust tier when rendering
  // edge-level provenance fallbacks (e.g. strains whose second parent is still
  // waiting in the unresolved-parent gate, like Cinderella 99 → Jack Herer).
  const agreementToTier = (ag?: string | null): TrustTier => {
    if (ag === "disagreement") return "CONTRADICTED";
    if (ag === "multi_source") return "COMMUNITY_CONSENSUS";
    return "ANECDOTAL";
  };

  const activeEvidenceEdges = evidenceData?.edges ?? [];
  const edgeFallbackCards: ProvenanceCard[] =
    subjectGroups.length === 0 && activeEvidenceEdges.length > 0
      ? activeEvidenceEdges.map((edge) => {
          const avgConf =
            edge.observations.length > 0
              ? edge.observations.reduce((sum, o) => sum + (o.confidence ?? 0.5), 0) /
                edge.observations.length
              : 0.5;
          const byUrl = new Map<string, ProvenanceSource>();
          for (const o of edge.observations) {
            const url = (o.sourceUrl || "").trim();
            if (!url || byUrl.has(url)) continue;
            byUrl.set(url, {
              url,
              title: (o.sourceTitle || "").trim(),
              waybackUrl: (o.waybackUrl || "").trim(),
              sourceKind: o.sourceKind ?? null,
              authorHandle: o.authorHandle ?? null,
              publishedAt: o.publishedAt ?? null,
            });
          }
          const bestObs = edge.observations.find((o) => (o.excerpt || "").trim()) ?? edge.observations[0];
          return {
            key: `edge-prov::${edge.parent}`,
            type: "PARENT EDGE",
            sourceCount: byUrl.size || edge.observations.length,
            assertion: `${name} ← ${edge.parentName}`,
            excerpt: trimExcerpt(bestObs?.excerpt),
            tier: agreementToTier(edge.agreement),
            confidence: avgConf,
            sources: Array.from(byUrl.values()),
          };
        })
      : [];

  // Provenance cards: one card per distinct subject lineage account (with
  // its quoted excerpt) + edge-backed provenance fallback when active parent
  // edges exist without a 2-parent Claim node + one per other claim type.
  const provenanceCards: ProvenanceCard[] = [
    ...subjectGroups.map((g) => ({
      key: g.key,
      type: "LINEAGE",
      sourceCount: g.sourceUrls.length,
      assertion: g.assertion,
      excerpt: trimExcerpt(g.best.data.excerpt),
      tier: (g.best.data.trust_tier as TrustTier) ?? undefined,
      confidence: typeof g.best.data.confidence === "number" ? g.best.data.confidence : 0.5,
      sources: cardSources(g.claims),
    })),
    ...edgeFallbackCards,
    ...otherClaims.map((c) => {
      const u = String((c.data.source_url as string) || "").trim();
      return {
        key: c.id,
        type: String((c.data.type as string) || "CLAIM"),
        sourceCount: u ? 1 : 0,
        assertion: String(c.data.value ?? c.label),
        excerpt: trimExcerpt(c.data.excerpt),
        tier: (c.data.trust_tier as TrustTier) ?? undefined,
        confidence: typeof c.data.confidence === "number" ? c.data.confidence : 0.5,
        sources: cardSources([c]),
      };
    }),
  ];

  const hasLineageSection =
    lineageClaims.length > 0 || activeEvidenceEdges.length > 0 || conflictingAccounts;

  // Reader stat band — every number traceable to API fields.
  const directParentCount = response.edges.filter(
    (e) => e.type === "CHILD_OF" && e.source === response.center_node_id
  ).length;
  const statBand: Array<{ value: number | string; label: string; color: string }> = [
    { value: directParentCount, label: "Parents on file", color: GOLD_DIM },
    ...(conflictingAccounts && !(isCurated && curatedTier === "VERIFIED")
      ? [{ value: "Disputed", label: "Lineage status", color: DANGER }]
      : []),
    { value: sourcesConsulted, label: "Sources consulted", color: TEAL },
    { value: independentDomains, label: "Independent domains", color: INK_SOFT },
    { value: hasLineage ? `${subjectPct}%` : "—", label: "Subject confidence", color: INK },
    // Verified is human-only and stays unmentioned until it exists.
    ...(verified > 0 ? [{ value: verified, label: "Verified", color: ACCENT }] : []),
  ];

  // Freshness — from the KB's own timestamps. Absent timestamps mean the
  // segment (or the whole line) is omitted, never rendered as "Unknown".
  const lastResearched = (center?.data.last_researched as number | null | undefined) ?? null;
  const firstSeen = formatDate(center?.data.first_seen as number | null | undefined);
  const freshness: string[] = [];
  if (lastResearched) freshness.push(`Last researched ${relativeTime(lastResearched)}`);
  if (firstSeen) freshness.push(`First seen ${firstSeen}`);

  const hasObservationsSection = Boolean(
    evidenceData &&
      (evidenceData.edges.length > 0 || (evidenceData.quarantinedObservations?.length ?? 0) > 0)
  );
  const navEntries: Array<{ href: string; label: string }> = [
    { href: "#record", label: "The record — confidence, agreement, and what they mean" },
    ...(hasLineageSection
      ? [{ href: "#lineage", label: `Lineage on file — parentage accounts for ${name}` }]
      : []),
    ...(conflictingAccounts
      ? [{ href: "#conflicts", label: "Conflicting accounts — where sources disagree" }]
      : []),
    ...(provenanceCards.length > 0
      ? [{ href: "#provenance", label: "Claim provenance — each claim with its public source" }]
      : []),
    ...(hasObservationsSection
      ? [{ href: "#observations", label: "Raw parent observations & curation audit" }]
      : []),
  ];
  const numerals = ["i", "ii", "iii", "iv", "v", "vi"];

  // Deepen = a real research run for the subject. It is a network call in
  // dev by design: the run fans out across providers, lands in the ledger,
  // and its lineage claims speak the one shared claim shape.
  const handleDeepen = async () => {
    setDeepening(true);
    setDeepenError(null);
    setDeepenLlmError(null);
    try {
      const r = await submitResearch(name, 2, 30);
      setDeepenClaims(r.run.lineage_claims);
      setDeepenLlmError(r.run.llm_error ?? null);
      onDataChanged?.();
    } catch (e: unknown) {
      setDeepenClaims(null);
      setDeepenError(
        e instanceof Error ? e.message : "Could not reach research endpoint"
      );
    } finally {
      setDeepening(false);
    }
  };

  return (
    <div className="h-full overflow-y-auto" style={{ background: DESK }}>
      <div className="mx-auto max-w-[1120px] px-4 pb-16 pt-4 sm:px-8 sm:pb-20 sm:pt-6 xl:px-12">
        {/* ── Toolbar row ─────────────────────────────────────── */}
        <div className="mb-6 flex flex-wrap items-center justify-between gap-3">
          <button
            type="button"
            onClick={onBack}
            className="cursor-pointer rounded-lg border px-3.5 py-1.5 text-[10.5px] uppercase tracking-[0.12em] transition-colors hover:border-[var(--accent)] hover:text-[var(--text-primary)]"
            style={{ borderColor: PAPER_EDGE, color: INK_MUTED, fontFamily: SANS, background: "transparent" }}
          >
            ← Back to graph
          </button>
          <div className="flex items-center gap-3">
            <span className="text-[10px] uppercase tracking-[0.2em]" style={{ color: INK_FAINT, fontFamily: SANS }}>
              Research Dossier · {origin}
            </span>
          </div>
        </div>

        {/* ── Paper sheet ─────────────────────────────────────── */}
        <div
          className="rounded-2xl border px-5 pb-10 pt-8 shadow-[0_24px_80px_rgba(31,42,34,0.25)] sm:px-10 sm:pb-14 sm:pt-12 xl:px-16"
          style={{ background: PAPER, borderColor: PAPER_EDGE, color: INK }}
        >
          {/* Masthead */}
          <div className="grid grid-cols-1 gap-10 lg:grid-cols-[1fr_300px]">
            <div>
              <div
                className="mb-4 text-[10px] uppercase tracking-[0.24em]"
                style={{ color: GOLD_DIM, fontFamily: SANS }}
              >
                CRS-01 · Cannabis Research Sentinel
              </div>
              <h1
                className="mb-4"
                style={{ fontFamily: SERIF, fontSize: "clamp(2.6rem, 5vw, 3.6rem)", lineHeight: 1.02, fontWeight: 500, letterSpacing: "-0.01em", color: INK }}
              >
                {name}
              </h1>
              {profileLine.length > 0 && (
                <div
                  className="mb-4 text-[10.5px] uppercase tracking-[0.2em]"
                  style={{ color: INK_SOFT, fontFamily: SANS }}
                >
                  {profileLine.join(" · ")}
                </div>
              )}
              {summary ? (
                hasAttributedSummary ? (
                  <>
                    <blockquote
                      className="mb-2 max-w-[54ch]"
                      style={{ fontFamily: SERIF, fontStyle: "italic", fontSize: 17.5, lineHeight: 1.55, color: INK_SOFT }}
                    >
                      “{summary}”
                    </blockquote>
                    <div className="mb-1">
                      <a
                        href={summarySourceUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        title={summarySourceTitle || undefined}
                        className="text-[10px] uppercase tracking-[0.16em] underline underline-offset-2 hover:opacity-80"
                        style={{ color: INK_FAINT, fontFamily: SANS }}
                      >
                        — {sourceDomain(summarySourceUrl)}
                      </a>
                    </div>
                  </>
                ) : (
                  <p
                    className="mb-4 max-w-[54ch]"
                    style={{ fontFamily: SERIF, fontStyle: "italic", fontSize: 17, lineHeight: 1.5, color: INK_MUTED }}
                  >
                    {summary}
                  </p>
                )
              ) : (
                <p
                  className="mb-4 max-w-[54ch]"
                  style={{ fontFamily: SERIF, fontStyle: "italic", fontSize: 17, lineHeight: 1.5, color: INK_MUTED }}
                >
                  {`${response.stats.node_count} entities observed across ${response.stats.node_types["Strain"] ?? 0} strains at depth ${response.depth}.`}
                </p>
              )}
              <div
                className="text-[10px] uppercase tracking-[0.18em]"
                style={{
                  color: INK_FAINT,
                  fontFamily: SANS,
                  marginBottom: freshness.length > 0 ? 10 : 28,
                }}
              >
                {engines.size > 0
                  ? `Via ${Array.from(engines).slice(0, 4).join(" · ")}${engines.size > 4 ? ` +${engines.size - 4} more` : ""}`
                  : `Depth ${response.depth} · ${response.stats.node_count} nodes`}
              </div>
              {freshness.length > 0 && (
                <div
                  className="mb-7 text-[10px] uppercase tracking-[0.18em] tabular-nums"
                  style={{ color: INK_FAINT, fontFamily: SANS }}
                >
                  {freshness.join(" · ")}
                </div>
              )}
              <div className="flex flex-wrap items-center gap-3">
                <button
                  type="button"
                  onClick={handleDeepen}
                  disabled={deepening}
                  className="cursor-pointer rounded-lg px-4 py-2.5 text-[10.5px] font-semibold uppercase tracking-[0.14em] transition-opacity disabled:opacity-60"
                  style={{ background: ACCENT, color: "#0F2A1F", border: "none", fontFamily: SANS }}
                >
                  {deepening ? "Searching the open web…" : "Deepen research"}
                </button>
                {isCurated ? (
                  <CuratedBadge note={curatedNote} tier={curatedTier ?? subjectTier} />
                ) : hasLineage ? (
                  <TierChip tier={subjectTier} />
                ) : (
                  <span
                    className="inline-flex items-center rounded-full border px-2 py-0.5 text-[9px] font-medium uppercase tracking-[0.08em]"
                    style={{ color: INK_MUTED, borderColor: PAPER_EDGE, fontFamily: SANS }}
                  >
                    No lineage yet
                  </span>
                )}
                <span className="text-[11px] tabular-nums" style={{ color: INK_MUTED, fontFamily: SANS }}>
                  {hasLineage ? `subject confidence ${subjectPct}%` : "no lineage observations yet"}
                </span>
                <CurateControl
                  slug={response.slug}
                  displayName={name}
                  currentTier={subjectTier}
                  isCurated={isCurated}
                  onDataChanged={onDataChanged}
                />
              </div>
              {isCurated && curatedNote && (
                <div
                  className="mt-3 max-w-[58ch] rounded-lg border px-3.5 py-2 text-[12px]"
                  style={{ borderColor: `${ACCENT}55`, background: CARD_BG, color: INK_SOFT, fontFamily: SANS }}
                >
                  <span className="mr-2 text-[9.5px] font-semibold uppercase tracking-[0.14em]" style={{ color: ACCENT }}>
                    Curation note
                  </span>
                  <span>{curatedNote}</span>
                </div>
              )}

              {/* Contents — mirrors the real section list below */}
              <nav className="mt-10" aria-label="Dossier contents">
                <div className="mb-2.5 text-[9px] uppercase tracking-[0.2em]" style={{ color: INK_FAINT, fontFamily: SANS }}>
                  In this dossier
                </div>
                <ol className="flex flex-col gap-1.5" style={{ fontFamily: SERIF, fontSize: 15.5, color: INK_SOFT }}>
                  {navEntries.map((entry, i) => (
                    <li key={entry.href} className="flex items-baseline gap-3">
                      <span className="tabular-nums" style={{ color: GOLD_DIM, fontSize: 13 }}>
                        {numerals[i]}
                      </span>
                      <a href={entry.href} className="hover:underline underline-offset-4">
                        {entry.label}
                      </a>
                    </li>
                  ))}
                </ol>
              </nav>
            </div>

            <div className="flex flex-col gap-4">
              <MiniWheel response={response} onClick={onBack} />
            </div>
          </div>

          {/* Stat band — reader stats, not graph jargon */}
          <div
            className="mt-12 flex flex-wrap gap-y-6 border-y py-6"
            style={{ borderColor: PAPER_EDGE }}
          >
            {statBand.map((s, i) => (
              <div
                key={s.label}
                className={`min-w-[7.5rem] flex-1 px-3 sm:px-5 ${i > 0 ? "sm:border-l" : ""}`}
                style={{ borderColor: PAPER_EDGE }}
              >
                <div
                  className="tabular-nums"
                  style={{ fontFamily: SERIF, fontSize: 34, lineHeight: 1, color: s.color, fontWeight: 500 }}
                >
                  {s.value}
                </div>
                <div className="mt-2 text-[8.5px] uppercase tracking-[0.16em]" style={{ color: INK_MUTED, fontFamily: SANS }}>
                  {s.label}
                </div>
              </div>
            ))}
          </div>

          {/* ── The record ─────────────────────────────────────── */}
          <section id="record" className="mt-12 max-w-[70ch]">
            <h2 className="mb-4 text-[11px] uppercase tracking-[0.22em]" style={{ color: GOLD_DIM, fontFamily: SANS }}>
              The record
            </h2>
            <div style={{ fontFamily: SERIF, fontSize: 16.5, lineHeight: 1.65, color: INK_SOFT }}>
              <p className="mb-4">
                {name} is anchored at {subjectPct}% confidence ({getTrustTierLabel(subjectTier)} tier).
                The neighborhood spans {response.stats.node_count} nodes at depth {response.depth}.
                {" "}Trust composition: {community} community, {anecdotal} anecdotal
                {contradicted > 0 ? `, ${contradicted} contradicted` : ""}
                {verified > 0 ? `, ${verified} verified` : ""}.
              </p>
              <p className="mb-4">
                {totalEdges > 0 ? (
                  <>
                    Edge agreement: {greenEdges} multi-source ({Math.round((greenEdges / totalEdges) * 100)}%)
                    {amberEdges > 0 ? `, ${amberEdges} single-source` : ""}
                    {redEdges > 0 ? `, ${redEdges} where sources disagree` : ""}.
                  </>
                ) : (
                  <>No lineage edges recorded yet.</>
                )}{" "}
                {sourcesConsulted > 0 && (
                  <>
                    This dossier draws on {sourcesConsulted} consulted source{sourcesConsulted === 1 ? "" : "s"}
                    {independentDomains > 0
                      ? ` across ${independentDomains} independent domain${independentDomains === 1 ? "" : "s"}`
                      : ""}
                    .
                  </>
                )}
                {hasAttributedSummary && (
                  <> The description above is quoted verbatim from {sourceDomain(summarySourceUrl)}.</>
                )}
              </p>
            </div>
          </section>

          {/* ── Lineage ────────────────────────────────────────── */}
          {hasLineageSection && (
            <section id="lineage" className="mt-12">
              <h2 className="mb-1 text-[11px] uppercase tracking-[0.22em]" style={{ color: GOLD_DIM, fontFamily: SANS }}>
                Lineage on file
              </h2>
              <p className="mb-5" style={{ color: INK_MUTED, fontFamily: SERIF, fontSize: 14, fontStyle: "italic" }}>
                One line per distinct parentage account on record for {name}, with the number of
                sources asserting it.
              </p>
              {subjectGroups.length > 0 ? (
                <ul className="flex flex-col gap-3">
                  {subjectGroups.map((g) => (
                    <li
                      key={g.key}
                      className="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b pb-3"
                      style={{ borderColor: PAPER_EDGE }}
                    >
                      <span style={{ fontFamily: SERIF, fontSize: 22, fontStyle: "italic", color: INK }}>
                        {g.assertion}
                      </span>
                      <span className="ml-auto flex items-center gap-3">
                        <span className="text-[11px] tabular-nums" style={{ color: INK_MUTED, fontFamily: SANS }}>
                          {g.sourceUrls.length} source{g.sourceUrls.length === 1 ? "" : "s"}
                        </span>
                        <TierChip tier={g.best.data.trust_tier as TrustTier} />
                        <span className="text-[11px] tabular-nums" style={{ color: INK_MUTED, fontFamily: SANS }}>
                          {Math.round(((g.best.data.confidence as number | undefined) ?? 0.5) * 100)}%
                        </span>
                      </span>
                    </li>
                  ))}
                </ul>
              ) : activeEvidenceEdges.length > 0 ? (
                <ul className="flex flex-col gap-3">
                  {activeEvidenceEdges.map((edge) => {
                    const avgConf =
                      edge.observations.length > 0
                        ? edge.observations.reduce((sum, o) => sum + (o.confidence ?? 0.5), 0) /
                          edge.observations.length
                        : 0.5;
                    return (
                      <li
                        key={edge.parent}
                        className="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b pb-3"
                        style={{ borderColor: PAPER_EDGE }}
                      >
                        <span style={{ fontFamily: SERIF, fontSize: 22, fontStyle: "italic", color: INK }}>
                          {name} ← {edge.parentName}
                        </span>
                        <span className="ml-auto flex flex-wrap items-center gap-3">
                          <span className="text-[11px] tabular-nums" style={{ color: INK_MUTED, fontFamily: SANS }}>
                            {edge.observations.length} obs · {edge.domainCount} domain{edge.domainCount === 1 ? "" : "s"}
                          </span>
                          <TierChip tier={agreementToTier(edge.agreement)} />
                          <span className="text-[11px] tabular-nums" style={{ color: INK_MUTED, fontFamily: SANS }}>
                            {Math.round(avgConf * 100)}%
                          </span>
                        </span>
                      </li>
                    );
                  })}
                </ul>
              ) : null}

              {/* Neighboring strains' assertions — demoted, never hidden. */}
              {relatedGroups.length > 0 && (
                <details className="mt-8">
                  <summary
                    className="cursor-pointer text-[10px] uppercase tracking-[0.16em] hover:opacity-80"
                    style={{ color: INK_FAINT, fontFamily: SANS }}
                  >
                    Related strains on file ({relatedGroups.length})
                  </summary>
                  <ul className="mt-4 flex flex-col gap-2.5">
                    {relatedGroups.map((g) => (
                      <li
                        key={g.key}
                        className="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b pb-2.5"
                        style={{ borderColor: PAPER_EDGE }}
                      >
                        <span style={{ fontFamily: SERIF, fontSize: 16, fontStyle: "italic", color: INK_SOFT }}>
                          {g.assertion}
                        </span>
                        <span className="ml-auto flex items-center gap-3">
                          <span className="text-[10.5px] tabular-nums" style={{ color: INK_MUTED, fontFamily: SANS }}>
                            {g.sourceUrls.length} source{g.sourceUrls.length === 1 ? "" : "s"}
                          </span>
                          <TierChip tier={g.best.data.trust_tier as TrustTier} />
                        </span>
                      </li>
                    ))}
                  </ul>
                </details>
              )}

              {/* Conflicting parent sets — derived from backend raw observations,
                  with inline quarantine controls. */}
              {conflictingAccounts && (
                <div id="conflicts" className="mt-10">
                  <h3
                    className="mb-1 text-[10.5px] uppercase tracking-[0.2em]"
                    style={{ color: DANGER, fontFamily: SANS }}
                  >
                    Conflicting accounts
                  </h3>
                  <p className="mb-4" style={{ color: INK_MUTED, fontFamily: SERIF, fontSize: 14, fontStyle: "italic" }}>
                    Sources assert different parent sets for {name}. Every account is kept on
                    record — quarantine bad observations below to re-derive consensus.
                  </p>
                  <ConflictsPanel
                    slug={response.slug}
                    strainName={name}
                    onDataChanged={() => {
                      loadEvidence();
                      onDataChanged?.();
                    }}
                  />
                </div>
              )}

              {/* Assertions too malformed to parse — demoted, never hidden. */}
              {malformedLineage.length > 0 && (
                <details className="mt-8">
                  <summary
                    className="cursor-pointer text-[10px] uppercase tracking-[0.16em] hover:opacity-80"
                    style={{ color: INK_FAINT, fontFamily: SANS }}
                  >
                    Other recorded assertions ({malformedLineage.length})
                  </summary>
                  <ul className="mt-4 flex flex-col gap-2.5">
                    {malformedLineage.map((c) => (
                      <li key={c.id} className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                        <span style={{ fontFamily: SERIF, fontSize: 15.5, fontStyle: "italic", color: INK_SOFT }}>
                          {String(c.data.value ?? c.label)}
                        </span>
                        <TierChip tier={c.data.trust_tier as TrustTier} />
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </section>
          )}

          {/* ── Claim provenance ───────────────────────────────── */}
          <section id="provenance" className="mt-12">
            <h2 className="mb-2 text-[11px] uppercase tracking-[0.22em]" style={{ color: GOLD_DIM, fontFamily: SANS }}>
              Claim provenance
            </h2>
            <p className="mb-6" style={{ color: INK_MUTED, fontFamily: SERIF, fontSize: 14, fontStyle: "italic" }}>
              Every assertion below is traceable to a public source. A missing connection is
              more honest than a false one — claims stay listed even when sources disagree.
            </p>
            {provenanceCards.length === 0 ? (
              <p className="text-[14px]" style={{ color: INK_MUTED, fontFamily: SERIF }}>
                No sourced claims recorded for this strain yet.
              </p>
            ) : (
              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                {provenanceCards.map((card, i) => (
                  <ProvenanceCardView key={card.key} card={card} index={i} />
                ))}
              </div>
            )}
          </section>

          {/* ── Candidate parents waiting in the gate ─────────── */}
          {pendingForStrain.length > 0 && (
            <section className="mt-10 rounded-xl border p-5" style={{ borderColor: `${ACCENT}55`, background: CARD_BG }}>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-[11px] uppercase tracking-[0.22em]" style={{ color: ACCENT, fontFamily: SANS }}>
                  Candidate parents awaiting review ({pendingForStrain.length})
                </h2>
                {onOpenPending && (
                  <button
                    type="button"
                    onClick={() => onOpenPending(response.slug)}
                    className="cursor-pointer rounded-lg border px-3 py-1 text-[10px] uppercase tracking-[0.12em] hover:opacity-85"
                    style={{ borderColor: ACCENT, color: ACCENT, fontFamily: SANS, background: "transparent" }}
                  >
                    Open review queue →
                  </button>
                )}
              </div>
              <p className="mt-2 text-[13px] italic" style={{ color: INK_MUTED, fontFamily: SERIF }}>
                Public sources cited these parent names for {name}, but the KB has not researched them yet. Click any name to research it live on the open web (which automatically links it), or curate it in the queue.
              </p>
              <div className="mt-3 flex flex-wrap gap-2">
                {pendingForStrain.map((p) => (
                  <button
                    key={p.parentSlug}
                    type="button"
                    onClick={() => onExploreStrain?.(p.parentName)}
                    title={`Research ${p.parentName} live on the open web`}
                    className="cursor-pointer rounded-full border px-3 py-1 text-[11px] transition-colors hover:border-[var(--accent)]"
                    style={{ borderColor: PAPER_EDGE, background: PAPER, color: INK, fontFamily: SANS }}
                  >
                    {p.parentName}{" "}
                    <span style={{ color: INK_FAINT }}>({p.observationCount} obs)</span>{" "}
                    <span style={{ color: ACCENT }}>↗</span>
                  </button>
                ))}
              </div>
            </section>
          )}

          {/* ── Raw edge observations & quarantine/restore audit ─ */}
          {evidenceData && (evidenceData.edges.length > 0 || (evidenceData.quarantinedObservations?.length ?? 0) > 0) && (
            <section id="observations" className="mt-12">
              <h2 className="mb-2 text-[11px] uppercase tracking-[0.22em]" style={{ color: GOLD_DIM, fontFamily: SANS }}>
                Raw parent observations &amp; curation
              </h2>
              <p className="mb-5" style={{ color: INK_MUTED, fontFamily: SERIF, fontSize: 14, fontStyle: "italic" }}>
                Every raw observation row behind {name}&apos;s parent edges. Quarantine bad extractions on any tier — raw rows stay on file and can be restored anytime.
              </p>
              {evidenceError && (
                <div className="mb-4 rounded-lg border px-3 py-2 text-[11.5px]" style={{ borderColor: `${DANGER}66`, color: DANGER, fontFamily: SANS }}>
                  {evidenceError}
                </div>
              )}
              <div className="flex flex-col gap-4">
                {evidenceData.edges.map((edge) => (
                  <div
                    key={edge.parent}
                    className="rounded-xl border p-4"
                    style={{ borderColor: PAPER_EDGE, background: CARD_BG }}
                  >
                    <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                      <div style={{ fontFamily: SERIF, fontSize: 19, fontStyle: "italic", color: INK }}>
                        {name} → {edge.parentName}
                      </div>
                      <span className="text-[10px] uppercase tracking-[0.12em]" style={{ color: INK_MUTED, fontFamily: SANS }}>
                        {edge.observations.length} obs · {edge.domainCount} domain{edge.domainCount === 1 ? "" : "s"} · {edge.agreement ?? "uncomputed"}
                      </span>
                    </div>
                    <div className="flex flex-col gap-2">
                      {edge.observations.map((obs, oi) => {
                        const key = `${response.slug}|${edge.parent}|${obs.sourceUrl}`;
                        return (
                          <div
                            key={`${obs.sourceUrl}-${oi}`}
                            className="flex flex-wrap items-start justify-between gap-3 border-t pt-2 first:border-t-0 first:pt-0"
                            style={{ borderColor: PAPER_EDGE }}
                          >
                            <div className="min-w-0 flex-1">
                              <div className="text-[12.5px] italic leading-relaxed" style={{ color: INK_SOFT, fontFamily: SERIF }}>
                                {obs.excerpt ? `“${obs.excerpt}”` : "No excerpt recorded"}
                              </div>
                              <div className="mt-1 flex flex-wrap items-center gap-x-2 text-[10.5px]" style={{ color: INK_FAINT, fontFamily: SANS }}>
                                {isSafeHttpUrl(obs.sourceUrl) ? (
                                  <a
                                    href={obs.sourceUrl}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                    className="underline underline-offset-2"
                                    style={{ color: GOLD_DIM }}
                                  >
                                    {sourceDomain(obs.sourceUrl)}
                                  </a>
                                ) : (
                                  <span>{obs.sourceUrl}</span>
                                )}
                                <span>· {obs.engine || "web"} · {Math.round(obs.confidence * 100)}% · {relativeTime(obs.observedAt)}</span>
                              </div>
                            </div>
                            <button
                              type="button"
                              disabled={evidenceBusyKey === key}
                              onClick={() =>
                                handleObservationQuarantine(response.slug, edge.parent, obs.sourceUrl, true)
                              }
                              className="shrink-0 cursor-pointer rounded-md border px-2.5 py-1 text-[9.5px] uppercase tracking-[0.1em] disabled:opacity-50"
                              style={{ borderColor: `${DANGER}55`, color: DANGER, fontFamily: SANS, background: "transparent" }}
                            >
                              {evidenceBusyKey === key ? "…" : "Quarantine"}
                            </button>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                ))}
              </div>

              {(evidenceData.quarantinedObservations?.length ?? 0) > 0 && (
                <details className="mt-6 rounded-xl border p-4" style={{ borderColor: PAPER_EDGE, background: PAPER }}>
                  <summary
                    className="cursor-pointer text-[10.5px] uppercase tracking-[0.16em]"
                    style={{ color: INK_MUTED, fontFamily: SANS }}
                  >
                    Quarantined observations on file ({evidenceData.quarantinedObservations?.length ?? 0}) — inspect or restore
                  </summary>
                  <div className="mt-3 flex flex-col gap-2.5">
                    {(evidenceData.quarantinedObservations ?? []).map((q, qi) => {
                      const key = `${q.childSlug}|${q.rawParentSlug}|${q.sourceUrl}`;
                      return (
                        <div
                          key={`${q.rawParentSlug}-${q.sourceUrl}-${qi}`}
                          className="flex flex-wrap items-start justify-between gap-3 rounded-lg border p-3"
                          style={{ borderColor: PAPER_EDGE, background: CARD_BG }}
                        >
                          <div className="min-w-0 flex-1">
                            <div className="text-[11px] font-medium" style={{ color: INK, fontFamily: SANS }}>
                              Parent: {q.parentName}{" "}
                              <span style={{ color: INK_FAINT }}>
                                ({q.quarantineReason ?? "human-quarantined"})
                              </span>
                            </div>
                            <div className="mt-0.5 text-[12px] italic" style={{ color: INK_MUTED, fontFamily: SERIF }}>
                              {q.excerpt ? `“${q.excerpt}”` : "No excerpt"}
                            </div>
                            <div className="mt-0.5 text-[10px]" style={{ color: INK_FAINT, fontFamily: SANS }}>
                              {sourceDomain(q.sourceUrl)} · {relativeTime(q.observedAt)}
                            </div>
                          </div>
                          <button
                            type="button"
                            disabled={evidenceBusyKey === key}
                            onClick={() =>
                              handleObservationQuarantine(q.childSlug, q.rawParentSlug, q.sourceUrl, false)
                            }
                            className="shrink-0 cursor-pointer rounded-md border px-2.5 py-1 text-[9.5px] uppercase tracking-[0.1em] disabled:opacity-50"
                            style={{ borderColor: `${TEAL}66`, color: TEAL, fontFamily: SANS, background: "transparent" }}
                          >
                            {evidenceBusyKey === key ? "…" : "Restore"}
                          </button>
                        </div>
                      );
                    })}
                  </div>
                </details>
              )}
            </section>
          )}

          {/* ── Colophon ───────────────────────────────────────── */}
          <div
            className="mt-14 border-t pt-5 text-[9.5px] uppercase tracking-[0.16em]"
            style={{ borderColor: PAPER_EDGE, color: INK_FAINT, fontFamily: SANS }}
          >
            Compiled by CRS-01 · {independentDomains} {independentDomains === 1 ? "domain" : "domains"} · {totalEdges} {totalEdges === 1 ? "edge" : "edges"} · depth {response.depth} ·
            tiers: verified = human curated · community = 2+ domains agree · anecdotal = single source ·
            red = contradicted · graph reading guide: outer ring = 40%, higher confidence pulls inward, edge color marks source agreement
          </div>
        </div>
      </div>

      {/* ── Fresh-from-the-web result card ────────────────────── */}
      {(deepenClaims || deepenError) && (
        <div
          className="fixed bottom-4 left-4 right-4 z-30 rounded-xl border p-4 shadow-2xl sm:bottom-6 sm:left-auto sm:right-6 sm:w-[360px]"
          style={{ background: "#1F3A2F", borderColor: deepenError ? DANGER : "#2A4A3A", color: "#EDE6D8", fontFamily: SANS, fontSize: 11.5 }}
        >
          <div className="mb-2 flex items-center justify-between gap-2">
            <span
              className="text-[9.5px] uppercase tracking-[0.14em]"
              style={{ color: deepenError ? DANGER : ACCENT }}
            >
              {deepenError
                ? "Deepen research failed"
                : deepenClaims && deepenClaims.length > 0
                ? `${deepenClaims.length} new claim${deepenClaims.length === 1 ? "" : "s"} from the web`
                : "No new claims found"}
            </span>
            <button
              onClick={() => {
                setDeepenClaims(null);
                setDeepenError(null);
                setDeepenLlmError(null);
              }}
              aria-label="Dismiss"
              className="cursor-pointer rounded border border-[#2A4A3A] px-2 text-[11px] text-[#8B9A8E] hover:text-[#EDE6D8]"
            >
              ✕
            </button>
          </div>
          {deepenError && (
            <div className="text-[11.5px] leading-relaxed" style={{ color: INK_SOFT }}>
              {deepenError}
            </div>
          )}
          {deepenLlmError && !deepenError && (
            <div
              className="mb-2.5 rounded-lg border px-2.5 py-2 text-[10.5px] leading-snug"
              style={{ borderColor: `${ACCENT}66`, background: `${ACCENT}1A`, color: INK_SOFT }}
            >
              <strong style={{ color: ACCENT }}>LLM degraded (pattern fallback):</strong>{" "}
              {deepenLlmError}
            </div>
          )}
          {(deepenClaims ?? []).map((c, idx) => (
            <div key={`${c.child}-${c.parent_a}-${c.parent_b}-${idx}`} className="border-t border-[#2A4A3A] py-2.5 first:border-t-0">
              <div className="mb-1 text-[9px] uppercase tracking-[0.1em] text-[var(--trust-anecdotal)]">
                LINEAGE · {Math.round(c.confidence * 100)}% · {c.source_engine}
                {c.tier ? ` · ${getTrustTierLabel(c.tier)}` : ""}
              </div>
              <div className="mb-1 text-[12px] leading-snug">
                {`${c.child || name} = ${c.parent_a} × ${c.parent_b}${c.extra_parents?.length ? " × " + c.extra_parents.join(" × ") : ""}`}
              </div>
              {isSafeHttpUrl(c.source_url) ? (
                <a
                  href={c.source_url}
                  target="_blank"
                  rel="noreferrer"
                  className="text-[9.5px] underline break-all"
                  style={{ color: "#8B9A8E" }}
                >
                  {c.source_url}
                </a>
              ) : (
                <span className="text-[9.5px] break-all" style={{ color: "#5A6B5F" }}>
                  {c.source_url}
                </span>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
