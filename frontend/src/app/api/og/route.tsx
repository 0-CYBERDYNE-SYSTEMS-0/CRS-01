import { ImageResponse } from "next/og";

import {
  TRUST_TIER_META,
  getTrustTierColor,
  getTrustTierLabel,
  type TrustTier,
} from "@/lib/types";

// =============================================================================
// /api/og — dynamic strain share card (PNG)
//
// Renders a dark forest-green editorial card for Discord / X (1200×630) or
// Instagram / nuggnotes (1080×1080). Everything shown is read from the KB
// neighborhood payload — a strain with no documented parents says exactly
// that, and an unreachable backend falls back to a generic CRS-01 card rather
// than inventing a lineage.
//
// Must be the Node runtime: the fetch runs server-side (SSRF-safe by being an
// explicit, allow-listed backend origin) and the default satori font is read
// from disk.
// =============================================================================

export const runtime = "nodejs";

const API_ORIGIN =
  process.env.INTERNAL_API_URL ||
  process.env.NEXT_PUBLIC_API_URL ||
  "http://127.0.0.1:8000/api/v1";

const FETCH_TIMEOUT_MS = 2500;
const MAX_SLUG_LENGTH = 120;
const MAX_NAME_LENGTH = 64;
const MAX_PARENTS_SHOWN = 4;

// Local page palette — deliberately NOT the trust-tier token hexes. Tier
// color is only ever sourced from `@/lib/types` below.
const DEEP = "#0F2A1F";
const SURFACE = "#1F3A2F";
const BORDER = "#2A4A3A";
const INK = "#EDE6D8";
const MUTED = "#8B9A8E";
const FAINT = "#5A6B5F";
const GOLD = TRUST_TIER_META.VERIFIED.color;

interface CardData {
  found: boolean;
  slug: string;
  name: string;
  tier?: TrustTier;
  conflicted: boolean;
  parents: string[];
  sourcesCount: number | null;
  domainCount: number | null;
}

function clampText(value: unknown, max: number): string {
  const text = String(value ?? "")
    .replace(/\s+/g, " ")
    .trim();
  if (text.length <= max) return text;
  return `${text.slice(0, max - 1).trimEnd()}…`;
}

/** Sanitize `?strain=` — collapse whitespace, cap length, and reject dot-only
 * or separator-only values. `encodeURIComponent(".")` is still `"."`, which a
 * client or proxy may collapse as a dot-segment, so such input never reaches a
 * backend URL. */
function sanitizeSlug(raw: string | null): string {
  const slug = String(raw ?? "")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, MAX_SLUG_LENGTH);
  if (!slug || /^[.\/\\]+$/.test(slug)) return "";
  return slug;
}

interface NeighborhoodPayload {
  center_node_id?: string;
  nodes?: Array<{
    id?: string;
    label?: string;
    data?: { name?: string; trust_tier?: string };
  }>;
  edges?: Array<{
    type?: string;
    source?: string;
    target?: string;
    data?: { source_domains?: unknown; agreement?: string };
  }>;
  stats?: { sources_consulted?: number };
}

async function loadNeighborhood(slug: string): Promise<NeighborhoodPayload | null> {
  try {
    const res = await fetch(
      `${API_ORIGIN}/graph/strains/${encodeURIComponent(slug)}/neighborhood?depth=1`,
      {
        cache: "no-store",
        headers: { Accept: "application/json" },
        signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
      }
    );
    if (!res.ok) return null;
    return (await res.json()) as NeighborhoodPayload;
  } catch {
    // Backend down, timed out, or a bad payload — fail open to the generic
    // card. Never guess a lineage from a failed request.
    return null;
  }
}

function deriveCard(slug: string, payload: NeighborhoodPayload | null): CardData {
  if (!payload) {
    return {
      found: false,
      slug,
      name: "CRS-01",
      conflicted: false,
      parents: [],
      sourcesCount: null,
      domainCount: null,
    };
  }
  const centerId = String(payload.center_node_id ?? "");
  const nodes = Array.isArray(payload.nodes) ? payload.nodes : [];
  const edges = Array.isArray(payload.edges) ? payload.edges : [];
  const nameById = new Map<string, string>();
  for (const n of nodes) {
    const id = String(n?.id ?? "");
    if (!id) continue;
    nameById.set(id, String(n?.data?.name ?? n?.label ?? id));
  }

  const center = nodes.find((n) => String(n?.id ?? "") === centerId);
  const name = clampText(center?.data?.name ?? center?.label ?? slug, MAX_NAME_LENGTH);
  const rawTier = center?.data?.trust_tier;
  const tier =
    rawTier === "VERIFIED" ||
    rawTier === "COMMUNITY_CONSENSUS" ||
    rawTier === "ANECDOTAL" ||
    rawTier === "CONTRADICTED"
      ? (rawTier as TrustTier)
      : undefined;

  const subjectEdges = edges.filter(
    (e) => e?.type === "CHILD_OF" && e.source === centerId
  );
  // A CONTRADICTED verdict or a disagreeing lineage edge means those edges are
  // competing claims, not one combined cross. Joining them into "A × B × C"
  // would assert a parent set no source ever reported.
  const conflicted =
    tier === "CONTRADICTED" ||
    subjectEdges.some((e) => e?.data?.agreement === "disagreement");

  // Observed parentage = CHILD_OF edges that START at the subject. Nothing
  // else counts as a parent, and a missing edge is left missing. Source
  // domains are likewise only those standing behind the subject's own
  // parentage, so the domain count agrees with the derived tier instead of
  // silently borrowing a neighbour's corroboration.
  const parents: string[] = [];
  const domains = new Set<string>();
  for (const e of subjectEdges) {
    const rawDomains = e?.data?.source_domains;
    if (Array.isArray(rawDomains)) {
      for (const d of rawDomains) {
        const dom = String(d ?? "").trim();
        if (dom) domains.add(dom);
      }
    }
    if (conflicted) continue;
    const parentName = nameById.get(String(e.target ?? "")) ?? String(e.target ?? "");
    if (parentName && !parents.includes(parentName)) parents.push(parentName);
  }

  const sourcesCount =
    typeof payload.stats?.sources_consulted === "number"
      ? payload.stats.sources_consulted
      : null;

  return {
    found: true,
    slug,
    name: name || slug,
    tier,
    conflicted,
    parents,
    sourcesCount,
    domainCount: domains.size > 0 ? domains.size : null,
  };
}

function lineageText(card: CardData): string {
  if (!card.found) return "Every documented lineage, on the record.";
  // Never flatten competing parent sets into one cross.
  if (card.conflicted) return "Conflicting lineage reports on file — inspect sources";
  if (card.parents.length === 0) return "No documented parentage on file";
  const shown = card.parents.slice(0, MAX_PARENTS_SHOWN);
  const extra = card.parents.length - shown.length;
  return `${shown.join(" × ")}${extra > 0 ? ` +${extra} more` : ""}`;
}

function metaText(card: CardData): string {
  if (!card.found) return "Ask for any strain to pull its lineage card.";
  const parts: string[] = [];
  if (card.sourcesCount !== null && card.sourcesCount > 0) {
    parts.push(`${card.sourcesCount} source${card.sourcesCount === 1 ? "" : "s"}`);
  }
  if (card.domainCount !== null && card.domainCount > 0) {
    parts.push(`${card.domainCount} independent domain${card.domainCount === 1 ? "" : "s"}`);
  }
  return parts.length > 0 ? parts.join(" · ") : "No sources on file yet";
}

function BrandMark({ size }: { size: number }) {
  return (
    <div style={{ display: "flex", alignItems: "center" }}>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          width: size,
          height: size,
          marginRight: size * 0.3,
          borderRadius: size * 0.24,
          border: `1px solid ${BORDER}`,
          backgroundColor: SURFACE,
          color: GOLD,
          fontSize: size * 0.52,
          lineHeight: 1,
        }}
      >
        S
      </div>
      <div style={{ display: "flex", flexDirection: "column" }}>
        <div style={{ color: INK, fontSize: size * 0.5, lineHeight: 1.25 }}>CRS-01</div>
        <div style={{ color: MUTED, fontSize: size * 0.27, letterSpacing: "0.22em" }}>
          CANNABIS RESEARCH SENTINEL
        </div>
      </div>
    </div>
  );
}

function buildCard(card: CardData, width: number, height: number) {
  const square = height >= width;
  const pad = square ? 76 : 56;
  const nameSize = square ? 92 : 72;
  const lineageSize = square ? 40 : 32;
  const metaSize = square ? 26 : 22;
  const footerSize = square ? 20 : 17;
  const tierColor = card.tier ? getTrustTierColor(card.tier) : MUTED;
  const tierLabel = card.tier ? getTrustTierLabel(card.tier) : null;

  return (
    <div
      style={{
        width: "100%",
        height: "100%",
        display: "flex",
        flexDirection: "column",
        justifyContent: "space-between",
        backgroundColor: DEEP,
        padding: pad,
        color: INK,
      }}
    >
      <div style={{ display: "flex", alignItems: "center" }}>
        <BrandMark size={square ? 62 : 52} />
      </div>

      <div style={{ display: "flex", flexDirection: "column" }}>
        {tierLabel && (
          <div
            style={{
              display: "flex",
              alignSelf: "flex-start",
              marginBottom: square ? 28 : 20,
              paddingTop: 6,
              paddingBottom: 6,
              paddingLeft: 14,
              paddingRight: 14,
              borderRadius: 999,
              border: `1px solid ${tierColor}`,
              color: tierColor,
              fontSize: square ? 24 : 20,
              letterSpacing: "0.12em",
            }}
          >
            {tierLabel.toUpperCase()}
          </div>
        )}
        <div
          style={{
            display: "flex",
            color: INK,
            fontSize: nameSize,
            lineHeight: 1.05,
            letterSpacing: "-0.01em",
            maxWidth: width - pad * 2,
          }}
        >
          {card.name}
        </div>
        <div
          style={{
            display: "flex",
            marginTop: square ? 26 : 20,
            color: card.conflicted ? tierColor : card.parents.length > 0 ? INK : FAINT,
            fontSize: lineageSize,
            lineHeight: 1.25,
            maxWidth: width - pad * 2,
          }}
        >
          {lineageText(card)}
        </div>
        <div
          style={{
            display: "flex",
            marginTop: square ? 20 : 16,
            color: MUTED,
            fontSize: metaSize,
            letterSpacing: "0.04em",
          }}
        >
          {metaText(card)}
        </div>
      </div>

      <div
        style={{
          display: "flex",
          color: FAINT,
          fontSize: footerSize,
          letterSpacing: "0.06em",
          borderTop: `1px solid ${BORDER}`,
          paddingTop: square ? 26 : 20,
        }}
      >
        A missing connection is more honest than a false one.
      </div>
    </div>
  );
}

export async function GET(request: Request): Promise<ImageResponse> {
  const { searchParams } = new URL(request.url);
  const slug = sanitizeSlug(searchParams.get("strain"));
  const format = searchParams.get("format") === "square" ? "square" : "og";

  const width = format === "square" ? 1080 : 1200;
  const height = format === "square" ? 1080 : 630;

  const payload = slug ? await loadNeighborhood(slug) : null;
  const card = slug ? deriveCard(slug, payload) : deriveCard("", null);

  return new ImageResponse(buildCard(card, width, height), {
    width,
    height,
    headers: { "Cache-Control": "public, max-age=300" },
  });
}
