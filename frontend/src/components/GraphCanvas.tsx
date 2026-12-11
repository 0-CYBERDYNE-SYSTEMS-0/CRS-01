"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  TRUST_TIER_META,
  dedupeClaimNodes,
  getTrustTierColor,
  getTrustTierLabel,
  nodeKindLabel,
  subjectHasLineage,
  type TrustTier,
  type NeighborhoodResponse,
  type NeighborhoodNode,
} from "@/lib/types";

// =============================================================================
// Visual constants — Earth Palette tokens. Tier hexes come from
// TRUST_TIER_META (the single token source) — never redeclared here.
// =============================================================================

const TIER_VERIFIED = TRUST_TIER_META.VERIFIED.color;
const TIER_COMMUNITY = TRUST_TIER_META.COMMUNITY_CONSENSUS.color;
const TIER_ANECDOTAL = TRUST_TIER_META.ANECDOTAL.color;
const TIER_CONTRADICTED = TRUST_TIER_META.CONTRADICTED.color;
const BG_DEEP = "#0F2A1F";
const BG_SURFACE = "#1F3A2F";
const BORDER = "#2A4A3A";
const TEXT_PRIMARY = "#EDE6D8";
const TEXT_MUTED = "#8B9A8E";
const TEXT_FAINT = "#5A6B5F";
const ACCENT = TIER_VERIFIED;

// =============================================================================
// Polar geometry — 580×580 base wheel with subject at center, paired with a
// dynamic viewBox computed from actual relaxed node + label bounds so nothing
// ever clips or collides across desktop, laptop, tablet, or phone viewports.
//
// Sector spans are disjoint by construction (there is a ≥9° moat between
// neighbors) so parents can never land in the claim arc or vice versa.
// Angles are SVG radians: 0 = right, +π/2 = bottom, π = left, 3π/2 = top.
// =============================================================================

export const WHEEL_W = 580;
export const WHEEL_H = 580;
export const WHEEL_CX = WHEEL_W / 2;
export const WHEEL_CY = WHEEL_H / 2;
export const WHEEL_R_MIN = 104;
export const WHEEL_R_MAX = 236;
const CENTER_R = 46;

/** Radial confidence scale matching MethodologyDrawer: 40% baseline sits on
 * the outer ring (WHEEL_R_MAX) and higher confidence pulls closer to center
 * (100% at WHEEL_R_MIN). */
export function confidenceToRadius(conf: number): number {
  const clamped = Math.max(0.4, Math.min(1, Number.isFinite(conf) ? conf : 0.4));
  const t = (clamped - 0.4) / 0.6;
  return WHEEL_R_MAX - t * (WHEEL_R_MAX - WHEEL_R_MIN);
}
const SECTOR_ARC_OUTER = WHEEL_R_MAX + 14;
const SECTOR_LABEL_R = WHEEL_R_MAX + 32;

const SECTOR_SPANS: Record<string, [number, number]> = {
  parent:  [-Math.PI * 0.45,  Math.PI * 0.08], // top → upper-right
  sibling: [ Math.PI * 0.13,  Math.PI * 0.47], // right
  breeder: [ Math.PI * 0.52,  Math.PI * 0.88], // bottom
  claim:   [ Math.PI * 0.93,  Math.PI * 1.48], // left, sweeping up toward top
};

type SectorId = keyof typeof SECTOR_SPANS;

export interface PolarPlacement {
  x: number;
  y: number;
  angle: number;
  sectorId: SectorId;
}

export interface WheelBounds {
  x: number;
  y: number;
  width: number;
  height: number;
}

function nodeBox(n: NeighborhoodNode): { w: number; h: number } {
  if (n.type === "Claim") return { w: 136, h: 52 };
  if (n.type === "Person") return { w: 106, h: 40 };
  return { w: 118, h: 40 };
}

// ── Disputed-node predicate (hidden by default per AGENTS.md) ───────
// A non-center node is treated as disputed when its own trust tier is
// CONTRADICTED, or when every non-claim (CHILD_OF) edge touching it is a
// disagreement. Ignoring ABOUT_STRAIN edges prevents a contradicted strain's
// own claim links from defeating the default-hidden rule (e.g. Chemdog 91 on GMO).
function getDisputedHiddenIds(response: NeighborhoodResponse): Set<string> {
  const centerId = response.center_node_id;
  const lineageAgreements = new Map<string, string[]>();
  for (const e of response.edges) {
    if (e.type === "ABOUT_STRAIN") continue;
    const ag = e.data?.agreement || "single_source";
    for (const nid of [e.source, e.target]) {
      if (!lineageAgreements.has(nid)) lineageAgreements.set(nid, []);
      lineageAgreements.get(nid)!.push(ag);
    }
  }
  const hidden = new Set<string>();
  for (const n of response.nodes) {
    if (n.id === centerId) continue;
    if (n.data.trust_tier === "CONTRADICTED") {
      hidden.add(n.id);
      continue;
    }
    const ags = lineageAgreements.get(n.id);
    if (ags && ags.length > 0 && ags.every((a) => a === "disagreement")) {
      hidden.add(n.id);
    }
  }
  return hidden;
}

// ── Sector placement by real relation OR fallback heuristic ──────────
function bucketNodes(
  nodes: NeighborhoodNode[],
  response: NeighborhoodResponse,
  showDisagreements: boolean
): Record<SectorId, NeighborhoodNode[]> {
  const centerId = response.center_node_id;
  const excluded = showDisagreements
    ? new Set<string>()
    : getDisputedHiddenIds(response);

  const buckets: Record<SectorId, NeighborhoodNode[]> = {
    parent: [], sibling: [], breeder: [], claim: [],
  };

  for (const n of nodes) {
    if (n.id === centerId || excluded.has(n.id)) continue;
    const rel = (n.data.relation as string) || "";

    if (n.type === "Claim" || rel === "claim") {
      buckets.claim.push(n);
    } else if (n.type === "Person" || rel === "breeder") {
      buckets.breeder.push(n);
    } else if (["parent", "ancestor"].includes(rel)) {
      buckets.parent.push(n);
    } else if (["sibling", "child", "descendant", "related"].includes(rel)) {
      buckets.sibling.push(n);
    } else {
      // Fallback heuristic for nodes without relation (legacy data).
      const type = n.type as string;
      if (type === "Strain") {
        const siblingHints = ["amnesia", "mkultra", "haze", "kush"];
        const isSibling = siblingHints.some((h) => n.id.toLowerCase().includes(h));
        buckets[isSibling ? "sibling" : "parent"].push(n);
      } else if (type === "Person") {
        buckets.breeder.push(n);
      } else {
        buckets.claim.push(n);
      }
    }
  }

  return buckets;
}

// ── Deterministic overlap relaxation ─────────────────────────────────
// Polar placement alone lets sibling cards collide when confidences (and
// therefore radii) are close. Push overlapping boxes apart along their
// shallowest axis, keep every card's actual rectangle clear of the center
// disc, and let the outer viewBox expand to fit instead of crushing cards
// against fixed walls.
function relaxPlacements(
  placements: Map<string, PolarPlacement>,
  nodesById: Map<string, NeighborhoodNode>
) {
  const ids = Array.from(placements.keys());
  if (ids.length === 0) return;

  const pos = ids.map((id) => ({ ...placements.get(id)! }));
  const orig = ids.map((id) => ({ ...placements.get(id)! }));
  const half = ids.map((id) => {
    const b = nodeBox(nodesById.get(id)!);
    return { w: b.w / 2 + 6, h: b.h / 2 + 6 };
  });

  const ITER = 120;
  const maxSoftRadius = WHEEL_R_MAX + 84;
  const minCenterClear = CENTER_R + 12;

  for (let it = 0; it < ITER; it++) {
    let moved = false;
    for (let i = 0; i < pos.length; i++) {
      for (let j = i + 1; j < pos.length; j++) {
        const a = pos[i], b = pos[j];
        const dx = b.x - a.x, dy = b.y - a.y;
        const ox = half[i].w + half[j].w - Math.abs(dx);
        const oy = half[i].h + half[j].h - Math.abs(dy);
        if (ox > 0 && oy > 0) {
          moved = true;
          if (ox < oy * 0.85) {
            const push = (dx >= 0 ? 1 : -1) * (ox / 2 + 0.5);
            a.x -= push; b.x += push;
          } else {
            const push = (dy >= 0 ? 1 : -1) * (oy / 2 + 0.5);
            a.y -= push; b.y += push;
          }
        }
      }
    }

    // Gentle spring toward sector origin fades out over the second half so
    // the final iterations finish with zero residual overlaps.
    const spring = it < 72 ? 0.025 * (1 - it / 72) : 0;

    for (let i = 0; i < pos.length; i++) {
      const p = pos[i], o = orig[i];
      if (spring > 0) {
        p.x += (o.x - p.x) * spring;
        p.y += (o.y - p.y) * spring;
      }

      // Soft outer leash so dense clusters stay cohesive without colliding.
      const rdx = p.x - WHEEL_CX, rdy = p.y - WHEEL_CY;
      const rdist = Math.hypot(rdx, rdy);
      if (rdist > maxSoftRadius && rdist > 0.001) {
        const pull = (rdist - maxSoftRadius) * 0.25;
        p.x -= (rdx / rdist) * pull;
        p.y -= (rdy / rdist) * pull;
      }

      // Exact AABB-vs-circle clearance around the center subject disc.
      const closestX = Math.max(p.x - half[i].w, Math.min(WHEEL_CX, p.x + half[i].w));
      const closestY = Math.max(p.y - half[i].h, Math.min(WHEEL_CY, p.y + half[i].h));
      const cdist = Math.hypot(closestX - WHEEL_CX, closestY - WHEEL_CY);
      if (cdist < minCenterClear) {
        const vdx = p.x - WHEEL_CX, vdy = p.y - WHEEL_CY;
        const vlen = Math.hypot(vdx, vdy);
        const dirX = vlen > 0.001 ? vdx / vlen : Math.cos(o.angle);
        const dirY = vlen > 0.001 ? vdy / vlen : Math.sin(o.angle);
        const push = minCenterClear - cdist + 1;
        p.x += dirX * push;
        p.y += dirY * push;
        moved = true;
      }
    }
    if (!moved && spring === 0) break;
  }

  ids.forEach((id, i) => {
    const p = placements.get(id)!;
    p.x = pos[i].x;
    p.y = pos[i].y;
  });
}

/** Compute per-sector label coordinates clear of any relaxed node cards. */
function computeSectorLabelPositions(
  placements: Map<string, PolarPlacement>,
  nodesById: Map<string, NeighborhoodNode>
): Record<SectorId, { x: number; y: number }> {
  const result = {} as Record<SectorId, { x: number; y: number }>;

  (Object.keys(SECTOR_SPANS) as SectorId[]).forEach((sid) => {
    const [a0, a1] = SECTOR_SPANS[sid];
    const am = (a0 + a1) / 2;
    const ux = Math.cos(am);
    const uy = Math.sin(am);
    let maxProj = SECTOR_ARC_OUTER + 8;

    for (const [id, p] of placements.entries()) {
      if (p.sectorId !== sid) continue;
      const node = nodesById.get(id);
      if (!node) continue;
      const b = nodeBox(node);
      // Project card's farthest corner along the sector midpoint ray.
      const relX = p.x - WHEEL_CX;
      const relY = p.y - WHEEL_CY;
      const proj =
        relX * ux +
        relY * uy +
        Math.abs(ux) * (b.w / 2) +
        Math.abs(uy) * (b.h / 2);
      if (proj > maxProj) maxProj = proj;
    }

    const lr = Math.max(SECTOR_LABEL_R, maxProj + 14);
    result[sid] = {
      x: WHEEL_CX + ux * lr,
      y: WHEEL_CY + uy * lr,
    };
  });

  return result;
}

/** Exact viewBox covering the wheel backdrop, all relaxed cards, and sector labels. */
function computeWheelBounds(
  placements: Map<string, PolarPlacement>,
  nodesById: Map<string, NeighborhoodNode>,
  sectorLabels: Record<SectorId, { x: number; y: number }>
): WheelBounds {
  let minX = WHEEL_CX - SECTOR_ARC_OUTER;
  let maxX = WHEEL_CX + SECTOR_ARC_OUTER;
  let minY = WHEEL_CY - SECTOR_ARC_OUTER;
  let maxY = WHEEL_CY + SECTOR_ARC_OUTER;

  for (const pos of Object.values(sectorLabels)) {
    minX = Math.min(minX, pos.x - 42);
    maxX = Math.max(maxX, pos.x + 42);
    minY = Math.min(minY, pos.y - 12);
    maxY = Math.max(maxY, pos.y + 12);
  }

  for (const [id, p] of placements.entries()) {
    const node = nodesById.get(id);
    if (!node) continue;
    const b = nodeBox(node);
    minX = Math.min(minX, p.x - b.w / 2);
    maxX = Math.max(maxX, p.x + b.w / 2);
    minY = Math.min(minY, p.y - b.h / 2);
    maxY = Math.max(maxY, p.y + b.h / 2);
  }

  const PAD_X = 16;
  const PAD_Y = 16;
  return {
    x: minX - PAD_X,
    y: minY - PAD_Y,
    width: maxX - minX + PAD_X * 2,
    height: maxY - minY + PAD_Y * 2,
  };
}

// ── Wheel capacity ───────────────────────────────────────────────────
// The claims arc physically fits ~6 cards; beyond that the wheel turns
// into the pile-up this layout exists to fix. Show the top claims by
// confidence and point at the dossier/sources for the full list.
export const WHEEL_CLAIM_LIMIT = 6;

// ── Public placement helper (wheel + report preview share it) ────────
export function computeWheelData(
  response: NeighborhoodResponse,
  showDisagreements: boolean
): {
  placements: Map<string, PolarPlacement>;
  hiddenClaims: number;
  bounds: WheelBounds;
  sectorLabelPositions: Record<SectorId, { x: number; y: number }>;
} {
  const placements = new Map<string, PolarPlacement>();
  const buckets = bucketNodes(response.nodes, response, showDisagreements);

  // Cap & deduplicate the claims bucket: subject's own claims FIRST, collapse
  // case-variant/identical claim strings, then highest confidence.
  const ranked = dedupeClaimNodes(buckets.claim, response);
  const hiddenClaims = Math.max(0, ranked.length - WHEEL_CLAIM_LIMIT);
  buckets.claim = ranked.slice(0, WHEEL_CLAIM_LIMIT);

  (Object.keys(buckets) as SectorId[]).forEach((sid) => {
    const items = buckets[sid];
    const [a0, a1] = SECTOR_SPANS[sid];
    items.forEach((n, i) => {
      const angle = a0 + (a1 - a0) * (items.length <= 1 ? 0.5 : (i + 0.5) / items.length);
      const conf = n.data.confidence ?? 0.5;
      const rel = String((n.data.relation as string) || "");
      // Multi-hop ancestors/descendants sit slightly farther outward so direct
      // parent → grandparent edges flow naturally away from the subject.
      const hopOffset = rel === "ancestor" || rel === "descendant" ? 26 : 0;
      // Three staggered radius lanes break the "same ring" pile-up before
      // relaxation runs; ±16 keeps radial ≈ confidence legible.
      const lane = ((i % 3) - 1) * 16;
      const dist = Math.max(
        WHEEL_R_MIN - 8,
        Math.min(WHEEL_R_MAX + 34, confidenceToRadius(conf) + lane + hopOffset)
      );
      placements.set(n.id, {
        x: WHEEL_CX + Math.cos(angle) * dist,
        y: WHEEL_CY + Math.sin(angle) * dist,
        angle,
        sectorId: sid,
      });
    });
  });

  const nodesById = new Map(response.nodes.map((n) => [n.id, n]));
  relaxPlacements(placements, nodesById);
  const sectorLabelPositions = computeSectorLabelPositions(placements, nodesById);
  const bounds = computeWheelBounds(placements, nodesById, sectorLabelPositions);
  return { placements, hiddenClaims, bounds, sectorLabelPositions };
}

// =============================================================================
// Trust-tier palette — getTrustTierColor is the only tier→hex path.
// =============================================================================

function edgeAgreementColor(edgeData: { color?: string } | undefined): string {
  const c = edgeData?.color;
  if (c === "green") return TIER_COMMUNITY;
  if (c === "red") return TIER_CONTRADICTED;
  return TIER_ANECDOTAL;
}

/** Label a satellite: FEMALE/MALE when the lineage edge to the subject agrees. */
function lineageRoleLabel(response: NeighborhoodResponse, nodeId: string): string {
  const edge = response.edges.find(
    (e) =>
      e.type === "CHILD_OF" &&
      e.source === response.center_node_id &&
      e.target === nodeId
  );
  const role = edge?.data?.role;
  if (role === "female" || role === "male") return role.toUpperCase();
  return "STRAIN";
}

// =============================================================================
// Polar Wheel SVG — interactive: hover popovers, relationship highlighting,
// click-to-select (the detail card renders in the page's context rail).
//
// Render hierarchy (bottom → top):
//   1. confidence rings + sector arcs (backdrop)
//   2. spokes (connectors, emphasized for the hovered node)
//   3. nodes (content; unrelated ones dim when something is focused)
//   4. hover popover (top-most, never obscured)
// =============================================================================

function PolarWheel({
  response,
  placements,
  bounds,
  sectorLabelPositions,
  hoveredId,
  selectedId,
  onHover,
  onSelect,
}: {
  response: NeighborhoodResponse;
  placements: Map<string, PolarPlacement>;
  bounds: WheelBounds;
  sectorLabelPositions: Record<SectorId, { x: number; y: number }>;
  hoveredId: string | null;
  selectedId: string | null;
  onHover: (id: string | null) => void;
  onSelect: (id: string | null) => void;
}) {
  const centerNode = response.nodes.find((n) => n.id === response.center_node_id);
  const centerLabel = centerNode?.data.name ?? centerNode?.label ?? response.slug;
  // Missing tier falls back to ANECDOTAL — never assert an unearned tier.
  const centerTier: TrustTier = (centerNode?.data.trust_tier as TrustTier) ?? "ANECDOTAL";
  const hasLineage = subjectHasLineage(response);
  const centerConf = centerNode?.data.confidence ?? 0;
  const centerColor = getTrustTierColor(centerTier);
  const centerOrigin = (centerNode?.data.origin as string) || "";

  // ── Relationship layers: direct neighbors of the hovered node stay
  //    bright; everything else recedes. Hover wins; when the pointer is
  //    elsewhere, an open selection keeps itself + its neighbors bright. ─
  const focusId = hoveredId ?? selectedId;
  const neighbors = useMemo(() => {
    const set = new Set<string>();
    if (focusId) {
      set.add(focusId);
      for (const e of response.edges) {
        if (e.source === focusId) set.add(e.target);
        if (e.target === focusId) set.add(e.source);
      }
    }
    return set;
  }, [focusId, response.edges]);

  const hoveredNode = hoveredId
    ? response.nodes.find((n) => n.id === hoveredId)
    : null;
  // The center node has no placements entry — synthesize one so its
  // hover popover renders like any satellite's.
  let hoveredPlacement: PolarPlacement | null =
    (hoveredId ? placements.get(hoveredId) : null) ?? null;
  if (!hoveredPlacement && hoveredId === response.center_node_id) {
    hoveredPlacement = { x: WHEEL_CX, y: WHEEL_CY, angle: -Math.PI / 2, sectorId: "parent" };
  }
  const activeDim = hoveredId !== null || selectedId !== null;

  const SECTOR_LABELS: Record<SectorId, { label: string; color: string }> = {
    parent:  { label: "PARENTS",   color: TIER_VERIFIED },
    sibling: { label: "RELATED",   color: TIER_COMMUNITY },
    breeder: { label: "BREEDERS",  color: TIER_ANECDOTAL },
    claim:   { label: "CLAIMS",    color: TIER_VERIFIED },
  };

  return (
    <>
      {/* ── Layer 0: click-empty-space to deselect ─────────────── */}
      <rect
        x={bounds.x - bounds.width}
        y={bounds.y - bounds.height}
        width={bounds.width * 3}
        height={bounds.height * 3}
        fill="transparent"
        onClick={() => onSelect(null)}
      />

      {/* ── Layer 1: confidence rings (40% outer → 100% inner) ── */}
      {[0.4, 0.6, 0.8, 1.0].map((v) => {
        const r = confidenceToRadius(v);
        // Place percentage ticks inside the open moat between PARENTS and RELATED
        // so claim cards never occlude the 100% label.
        const tickAngle = Math.PI * 0.105;
        const tx = WHEEL_CX + Math.cos(tickAngle) * r;
        const ty = WHEEL_CY + Math.sin(tickAngle) * r;
        return (
          <g key={v}>
            <circle cx={WHEEL_CX} cy={WHEEL_CY} r={r} fill="none" stroke={BORDER} strokeOpacity={0.45} strokeDasharray="1 4" />
            <text
              x={tx}
              y={ty - 3}
              textAnchor="middle"
              fill={TEXT_FAINT}
              fontFamily="Inter, sans-serif"
              fontSize={8.5}
              letterSpacing="0.06em"
            >
              {Math.round(v * 100)}%
            </text>
          </g>
        );
      })}

      {/* ── Layer 1: sector arcs ──────────────────────────────── */}
      {(Object.keys(SECTOR_SPANS) as SectorId[]).map((sid) => {
        const [a0, a1] = SECTOR_SPANS[sid];
        const r1 = WHEEL_R_MIN, r2 = SECTOR_ARC_OUTER;
        const x0 = WHEEL_CX + Math.cos(a0) * r1, y0 = WHEEL_CY + Math.sin(a0) * r1;
        const x1 = WHEEL_CX + Math.cos(a1) * r1, y1 = WHEEL_CY + Math.sin(a1) * r1;
        const x2 = WHEEL_CX + Math.cos(a1) * r2, y2 = WHEEL_CY + Math.sin(a1) * r2;
        const x3 = WHEEL_CX + Math.cos(a0) * r2, y3 = WHEEL_CY + Math.sin(a0) * r2;
        const large = a1 - a0 > Math.PI ? 1 : 0;
        const color = SECTOR_LABELS[sid].color;
        const labelPos = sectorLabelPositions[sid];
        return (
          <g key={sid}>
            <path
              d={`M${x0},${y0} L${x3},${y3} A${r2},${r2} 0 ${large} 1 ${x2},${y2} L${x1},${y1} A${r1},${r1} 0 ${large} 0 ${x0},${y0} Z`}
              fill={color} fillOpacity={0.05}
              stroke={color} strokeOpacity={0.28} strokeDasharray="2 5"
            />
            <text
              x={labelPos.x}
              y={labelPos.y}
              textAnchor="middle"
              dominantBaseline="middle"
              fill={color}
              fontFamily="Inter, sans-serif"
              fontSize={9.5}
              letterSpacing="0.16em"
              fontWeight={500}
              pointerEvents="none"
            >
              {SECTOR_LABELS[sid].label}
            </text>
          </g>
        );
      })}

      {/* ── Layer 2: true topology edges (direct spokes + multi-hop arcs) ─── */}
      {(() => {
        const centerId = response.center_node_id;
        const coordOf = (id: string): { x: number; y: number } | null =>
          id === centerId ? { x: WHEEL_CX, y: WHEEL_CY } : placements.get(id) ?? null;

        // Render every real edge whose endpoints are both placed, preferring
        // CHILD_OF over ABOUT_STRAIN when two nodes share multiple edges.
        const byPair = new Map<string, NeighborhoodResponse["edges"][number]>();
        for (const e of response.edges) {
          if (!coordOf(e.source) || !coordOf(e.target) || e.source === e.target) continue;
          const pairKey = [e.source, e.target].sort().join("↔");
          const existing = byPair.get(pairKey);
          if (!existing || (existing.type === "ABOUT_STRAIN" && e.type !== "ABOUT_STRAIN")) {
            byPair.set(pairKey, e);
          }
        }

        const connectedIds = new Set<string>([centerId]);
        const renderedEdges = Array.from(byPair.entries()).map(([pairKey, e]) => {
          const a = coordOf(e.source)!;
          const b = coordOf(e.target)!;
          connectedIds.add(e.source);
          connectedIds.add(e.target);
          const cls = edgeAgreementColor(e.data);
          const touchesCenter = e.source === centerId || e.target === centerId;
          const isHot =
            hoveredId === e.source ||
            hoveredId === e.target ||
            selectedId === e.source ||
            selectedId === e.target ||
            (touchesCenter && (neighbors.has(e.source) && neighbors.has(e.target)));

          if (touchesCenter) {
            return (
              <line
                key={`edge-${pairKey}`}
                x1={a.x}
                y1={a.y}
                x2={b.x}
                y2={b.y}
                stroke={cls}
                strokeWidth={isHot ? 2.2 : 1.4}
                strokeOpacity={activeDim && !isHot ? 0.15 : 0.9}
                strokeLinecap="round"
              />
            );
          }

          // Multi-hop edge between two satellite nodes (e.g. Zkittlez → Grape Ape):
          // bow gently outward from wheel center with a dashed stroke so breeders
          // see true parent-of-parent ancestry rather than false direct spokes.
          const mx = (a.x + b.x) / 2;
          const my = (a.y + b.y) / 2;
          const vx = mx - WHEEL_CX;
          const vy = my - WHEEL_CY;
          const vlen = Math.hypot(vx, vy) || 1;
          const cx = mx + (vx / vlen) * 18;
          const cy = my + (vy / vlen) * 18;
          return (
            <path
              key={`edge-${pairKey}`}
              d={`M ${a.x} ${a.y} Q ${cx} ${cy} ${b.x} ${b.y}`}
              fill="none"
              stroke={cls}
              strokeWidth={isHot ? 2.1 : 1.35}
              strokeOpacity={activeDim && !isHot ? 0.12 : 0.85}
              strokeDasharray="4 3"
              strokeLinecap="round"
            />
          );
        });

        // Subtle fallback guide line only for placed nodes whose bridge node
        // was filtered out (e.g. hidden disputed intermediate).
        const fallbacks = Array.from(placements.entries())
          .filter(([id]) => !connectedIds.has(id))
          .map(([id, p]) => {
            const isHot = hoveredId === id || selectedId === id;
            return (
              <line
                key={`fallback-${id}`}
                x1={WHEEL_CX}
                y1={WHEEL_CY}
                x2={p.x}
                y2={p.y}
                stroke={TIER_ANECDOTAL}
                strokeWidth={isHot ? 1.6 : 1}
                strokeOpacity={activeDim && !isHot ? 0.1 : 0.3}
                strokeDasharray="2 4"
                strokeLinecap="round"
              />
            );
          });

        return [...renderedEdges, ...fallbacks];
      })()}

      {/* ── Layer 3: nodes ─────────────────────────────────────── */}
      {Array.from(placements.entries()).map(([id, p]) => {
        const node = response.nodes.find((n) => n.id === id);
        if (!node) return null;
        const tier: TrustTier | undefined = node.data.trust_tier;
        const color = getTrustTierColor(tier);
        const isPerson = node.type === "Person";
        const isClaim = node.type === "Claim";
        const isHot = hoveredId === id || neighbors.has(id);
        const dimmed = activeDim && !isHot;
        const { w, h } = nodeBox(node);
        const x = p.x - w / 2;
        const y = p.y - h / 2;
        const label = String(node.data.name ?? node.label ?? id);
        const pct = Math.round((node.data.confidence ?? 0.5) * 100);
        return (
          <g
            key={id}
            transform={`translate(${x},${y})`}
            opacity={dimmed ? 0.3 : 1}
            style={{ cursor: "pointer", transition: "opacity .15s ease" }}
            onMouseEnter={() => onHover(id)}
            onMouseLeave={() => onHover(null)}
            onClick={(e) => { e.stopPropagation(); onSelect(selectedId === id ? null : id); }}
          >
            <rect width={w} height={h} rx={isPerson ? 18 : 8} fill={BG_SURFACE} stroke={color} strokeWidth={isHot ? 1.8 : 1.2} />
            <text x={w / 2} y={14} textAnchor="middle" fontFamily="Inter, sans-serif" fontSize={8} letterSpacing="0.11em" fill={TEXT_MUTED} fontWeight={500}>
              {isClaim ? `CLAIM · ${pct}%` : isPerson ? String(node.data.platform ?? "PERSON").toUpperCase() : lineageRoleLabel(response, id)}
            </text>
            {isClaim ? (
              <foreignObject x={6} y={18} width={w - 12} height={h - 22}>
                <div style={{ fontFamily: "var(--font-eb-garamond), 'EB Garamond', serif", fontSize: 11, lineHeight: 1.2, color: TEXT_PRIMARY, textAlign: "center", fontStyle: "italic" }}>
                  {label.length > 32 ? label.slice(0, 30) + "…" : label}
                </div>
              </foreignObject>
            ) : (
              <text x={w / 2} y={h - 9} textAnchor="middle" fontFamily="var(--font-eb-garamond), 'EB Garamond', serif" fontSize={14} fontStyle="italic" fill={TEXT_PRIMARY}>
                {isPerson ? "@" + label : label.length > 18 ? label.slice(0, 17) + "…" : label}
              </text>
            )}
          </g>
        );
      })}

      {/* ── Center node (always above spokes) ─────────────────── */}
      {(() => {
        const words = centerLabel.trim().split(/\s+/);
        let lines: string[] = [centerLabel];
        if (centerLabel.length > 13 && words.length > 1) {
          let bestIdx = 1;
          let bestDiff = Infinity;
          for (let i = 1; i < words.length; i++) {
            const a = words.slice(0, i).join(" ");
            const b = words.slice(i).join(" ");
            const diff = Math.abs(a.length - b.length);
            if (diff < bestDiff) {
              bestDiff = diff;
              bestIdx = i;
            }
          }
          lines = [words.slice(0, bestIdx).join(" "), words.slice(bestIdx).join(" ")];
        }
        const twoLines = lines.length > 1;
        const maxLineLen = Math.max(...lines.map((l) => l.length));
        const titleSize = twoLines
          ? maxLineLen > 12 ? 11.5 : 12.8
          : maxLineLen > 12 ? 12.5 : 15;
        return (
          <g
            transform={`translate(${WHEEL_CX - 64}, ${WHEEL_CY - 48})`}
            style={{ cursor: "pointer" }}
            onMouseEnter={() => onHover(response.center_node_id)}
            onMouseLeave={() => onHover(null)}
            onClick={(e) => {
              e.stopPropagation();
              onSelect(selectedId === response.center_node_id ? null : response.center_node_id);
            }}
          >
            <circle cx={64} cy={48} r={48} fill={BG_SURFACE} stroke={centerColor} strokeWidth={1.5} />
            <circle cx={64} cy={48} r={48} fill={`${centerColor}20`} pointerEvents="none" />
            <text x={64} y={twoLines ? 20 : 26} textAnchor="middle" fontFamily="Inter, sans-serif" fontSize={7.5} letterSpacing="0.14em" fill={centerColor} fontWeight={500}>
              SUBJECT
            </text>
            {twoLines ? (
              <text x={64} y={37} textAnchor="middle" fontFamily="var(--font-eb-garamond), 'EB Garamond', serif" fontSize={titleSize} fontStyle="italic" fill={TEXT_PRIMARY}>
                <tspan x={64} dy={0}>{lines[0]}</tspan>
                <tspan x={64} dy={14}>{lines[1]}</tspan>
              </text>
            ) : (
              <text x={64} y={46} textAnchor="middle" fontFamily="var(--font-eb-garamond), 'EB Garamond', serif" fontSize={titleSize} fontStyle="italic" fill={TEXT_PRIMARY}>
                {centerLabel}
              </text>
            )}
            <text x={64} y={twoLines ? 66 : 61} textAnchor="middle" fontFamily="Inter, sans-serif" fontSize={7.5} letterSpacing="0.04em" fill={TEXT_MUTED}>
              {hasLineage
                ? `${TRUST_TIER_META[centerTier]?.badge ?? getTrustTierLabel(centerTier)} · ${Math.round(centerConf * 100)}%`
                : "NO LINEAGE YET"}
            </text>
            {centerOrigin && (
              <text x={64} y={twoLines ? 78 : 73} textAnchor="middle" fontFamily="Inter, sans-serif" fontSize={6.5} letterSpacing="0.1em" fill={ACCENT}>
                {centerOrigin.toUpperCase()}
              </text>
            )}
          </g>
        );
      })()}

      {/* ── Layer 5: hover popover — always top-most ─────────── */}
      {hoveredId && hoveredNode && hoveredPlacement && selectedId !== hoveredId && (
        <HoverPopover
          node={hoveredNode}
          placement={hoveredPlacement}
          bounds={bounds}
          edgeCount={response.edges.filter(
            (e) => e.source === hoveredId || e.target === hoveredId
          ).length}
        />
      )}
    </>
  );
}

// ---------------------------------------------------------------------------
// Hover popover — small provenance card that rides above the wheel
// ---------------------------------------------------------------------------

const POPOVER_W = 176;
const POPOVER_H = 112;

function HoverPopover({
  node,
  placement,
  bounds,
  edgeCount,
}: {
  node: NeighborhoodNode;
  placement: PolarPlacement;
  bounds: WheelBounds;
  edgeCount: number;
}) {
  const tier: TrustTier | undefined = node.data.trust_tier;
  const color = getTrustTierColor(tier);
  const name = String(node.data.name ?? node.data.handle ?? node.label ?? node.id);
  const kind = nodeKindLabel(node);
  const rel = (node.data.relation as string) || "related";
  const conf = Math.round((node.data.confidence ?? 0.5) * 100);

  // Place above-right of the node, flipping and clamping inside the dynamic viewBox.
  let px = placement.x + 14;
  let py = placement.y - POPOVER_H - 8;
  if (px + POPOVER_W > bounds.x + bounds.width - 8) px = placement.x - POPOVER_W - 14;
  if (px < bounds.x + 8) px = bounds.x + 8;
  if (py < bounds.y + 8) py = placement.y + 26;
  if (py + POPOVER_H > bounds.y + bounds.height - 8) {
    py = Math.max(bounds.y + 8, bounds.y + bounds.height - POPOVER_H - 8);
  }

  return (
    <foreignObject
      x={px} y={py} width={POPOVER_W} height={110}
      pointerEvents="none"
      style={{ overflow: "visible" }}
    >
      <div
        style={{
          background: "rgba(19,26,21,0.97)",
          border: `1px solid ${color}`,
          borderRadius: 10,
          padding: "10px 12px",
          fontFamily: "Inter, sans-serif",
          color: TEXT_PRIMARY,
          boxShadow: "0 8px 32px rgba(0,0,0,0.65)",
          backdropFilter: "blur(6px)",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 6, marginBottom: 5 }}>
          <span style={{ fontSize: 8, letterSpacing: "0.14em", color: TEXT_MUTED, textTransform: "uppercase", fontWeight: 600 }}>
            {kind}
          </span>
          <span style={{ fontSize: 8, letterSpacing: "0.08em", color: TEXT_FAINT, textTransform: "uppercase" }}>
            {rel}
          </span>
          {tier && (
            <span style={{ marginLeft: "auto", fontSize: 7.5, letterSpacing: "0.06em", color, border: `1px solid ${color}60`, borderRadius: 4, padding: "1px 5px", textTransform: "uppercase" }}>
              {getTrustTierLabel(tier)}
            </span>
          )}
        </div>
        <div style={{ fontFamily: "var(--font-eb-garamond), 'EB Garamond', serif", fontSize: 15, fontStyle: "italic", color: TEXT_PRIMARY, marginBottom: 6, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
          {name}
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          <div style={{ flex: 1, height: 3, background: BORDER, borderRadius: 2, overflow: "hidden" }}>
            <div style={{ width: `${conf}%`, height: "100%", background: color, borderRadius: 2 }} />
          </div>
          <span style={{ fontSize: 9, color: TEXT_MUTED, fontVariantNumeric: "tabular-nums" }}>
            {conf}%
          </span>
        </div>
        <div style={{ marginTop: 6, fontSize: 9, letterSpacing: "0.06em", color: TEXT_FAINT, textTransform: "uppercase" }}>
          {edgeCount} connection{edgeCount === 1 ? "" : "s"} · click for detail
        </div>
      </div>
    </foreignObject>
  );
}

// =============================================================================
// Main GraphCanvas — the graph pane of the workspace.
// The wheel always fits on load; zoom in with the controls or mouse wheel,
// drag to pan, double-click (or ⛶) to return to fit.
// =============================================================================

const MIN_ZOOM = 1;
const MAX_ZOOM = 3;

export interface GraphCanvasProps {
  response: NeighborhoodResponse;
  selectedId: string | null;
  onSelect: (id: string | null) => void;
  /** Transient status text (e.g. "Refreshing…"). */
  status?: string | null;
}

export default function GraphCanvas({
  response,
  selectedId,
  onSelect,
  status = null,
}: GraphCanvasProps) {
  const [hoveredId, setHoveredId] = useState<string | null>(null);
  const [showDisagreements, setShowDisagreements] = useState(false);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 }); // viewBox units
  const svgRef = useRef<SVGSVGElement | null>(null);
  const dragState = useRef<{ px: number; py: number; panX: number; panY: number } | null>(null);
  const dragMoved = useRef(false);

  const { placements, hiddenClaims, bounds, sectorLabelPositions } = useMemo(
    () => computeWheelData(response, showDisagreements),
    [response, showDisagreements]
  );

  const disputedHiddenCount = useMemo(
    () => getDisputedHiddenIds(response).size,
    [response]
  );
  const disagreementCount = response.edges.filter(
    (e) => e.data?.agreement === "disagreement"
  ).length;
  const hasAnyDisputed = disputedHiddenCount > 0 || disagreementCount > 0;

  const vbCenterX = bounds.x + bounds.width / 2;
  const vbCenterY = bounds.y + bounds.height / 2;

  // ── Zoom / pan helpers ─────────────────────────────────────────────
  const clampPan = useCallback(
    (p: { x: number; y: number }, z: number) => {
      const limX = (bounds.width / 2) * (z - 1);
      const limY = (bounds.height / 2) * (z - 1);
      return {
        x: Math.min(Math.max(p.x, -limX), limX),
        y: Math.min(Math.max(p.y, -limY), limY),
      };
    },
    [bounds.width, bounds.height]
  );

  const applyZoom = useCallback(
    (nextRaw: number) => {
      const z = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, nextRaw));
      setZoom(z);
      setPan((prev) => (z <= MIN_ZOOM ? { x: 0, y: 0 } : clampPan(prev, z)));
    },
    [clampPan]
  );

  const resetView = useCallback(() => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
  }, []);

  // Reset whenever the strain changes.
  useEffect(() => {
    resetView();
  }, [response.slug, resetView]);

  // Wheel zoom needs a non-passive native listener to preventDefault.
  useEffect(() => {
    const svg = svgRef.current;
    if (!svg) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      applyZoom(zoom * Math.exp(-e.deltaY * 0.0014));
    };
    svg.addEventListener("wheel", onWheel, { passive: false });
    return () => svg.removeEventListener("wheel", onWheel);
  }, [zoom, applyZoom]);

  const pxToVb = () => {
    const svg = svgRef.current;
    if (!svg) return 1;
    const r = svg.getBoundingClientRect();
    return Math.max(
      bounds.width / Math.max(1, r.width),
      bounds.height / Math.max(1, r.height)
    );
  };

  const handlePointerDown = (e: React.PointerEvent<SVGSVGElement>) => {
    if (zoom <= MIN_ZOOM) return;
    dragState.current = { px: e.clientX, py: e.clientY, panX: pan.x, panY: pan.y };
    dragMoved.current = false;
    svgRef.current?.setPointerCapture(e.pointerId);
  };

  const handlePointerMove = (e: React.PointerEvent<SVGSVGElement>) => {
    const d = dragState.current;
    if (!d) return;
    const k = pxToVb();
    const dx = (e.clientX - d.px) * k;
    const dy = (e.clientY - d.py) * k;
    if (Math.hypot(e.clientX - d.px, e.clientY - d.py) > 4) dragMoved.current = true;
    setPan(clampPan({ x: d.panX + dx, y: d.panY + dy }, zoom));
  };

  const handlePointerUp = () => {
    dragState.current = null;
    // Let the click event fire first, then clear the moved flag.
    setTimeout(() => { dragMoved.current = false; }, 0);
  };

  // Swallow node clicks that were really the end of a pan drag.
  const guardedSelect = useCallback(
    (id: string | null) => {
      if (dragMoved.current) return;
      onSelect(id);
    },
    [onSelect]
  );

  const transform = `translate(${(1 - zoom) * vbCenterX + pan.x} ${(1 - zoom) * vbCenterY + pan.y}) scale(${zoom})`;

  return (
    <div
      className="pane-vignette relative flex h-full w-full flex-col overflow-hidden"
      style={{
        background: BG_DEEP,
        backgroundImage:
          "radial-gradient(circle at 30% 25%, rgba(212,160,23,0.07), transparent 60%), radial-gradient(circle at 70% 80%, rgba(45,212,191,0.06), transparent 65%)",
      }}
    >
      {/* ── Interactive SVG stage (fills all height above legend footer) ─ */}
      <div className="relative min-h-0 flex-1 overflow-hidden pt-9 sm:pt-0">
        <svg
          ref={svgRef}
          viewBox={`${bounds.x} ${bounds.y} ${bounds.width} ${bounds.height}`}
          preserveAspectRatio="xMidYMid meet"
          style={{
            width: "100%",
            height: "100%",
            display: "block",
            cursor: dragState.current ? "grabbing" : zoom > MIN_ZOOM ? "grab" : "default",
            touchAction: "none",
            userSelect: "none",
            WebkitUserSelect: "none",
          }}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={handlePointerUp}
          onDoubleClick={resetView}
        >
          <g transform={transform}>
            <PolarWheel
              response={response}
              placements={placements}
              bounds={bounds}
              sectorLabelPositions={sectorLabelPositions}
              hoveredId={hoveredId}
              selectedId={selectedId}
              onHover={setHoveredId}
              onSelect={guardedSelect}
            />
          </g>
        </svg>

        {/* ── Top-left chrome: disputes toggle + status ──────────── */}
        <div className="pointer-events-none absolute left-3 top-3 z-10 flex flex-col items-start gap-1.5 sm:left-3.5 sm:top-3.5">
          {disputedHiddenCount > 0 && (
            <button
              type="button"
              onClick={() => setShowDisagreements((v) => !v)}
              aria-pressed={showDisagreements}
              className="pointer-events-auto flex cursor-pointer items-center gap-1.5 rounded-full border px-3 py-1.5 text-[10px] uppercase tracking-[0.1em] transition-colors"
              style={{
                borderColor: showDisagreements ? TIER_CONTRADICTED : BORDER,
                color: showDisagreements ? TIER_CONTRADICTED : TEXT_MUTED,
                background: showDisagreements ? "rgba(239,68,68,0.12)" : "rgba(19,26,21,0.72)",
                backdropFilter: "blur(10px)",
              }}
            >
              <span
                className="h-1.5 w-1.5 rounded-full"
                style={{ background: showDisagreements ? TIER_CONTRADICTED : TEXT_FAINT }}
                aria-hidden
              />
              {showDisagreements ? "Hide" : "Show"} {disputedHiddenCount} disputed
            </button>
          )}
          {status && (
            <div
              className="pointer-events-auto rounded-full border px-3 py-1 text-[10px] uppercase tracking-[0.08em]"
              style={{
                borderColor: BORDER,
                color: TEXT_MUTED,
                background: "rgba(19,26,21,0.9)",
              }}
            >
              {status}
            </div>
          )}
        </div>

        {/* ── Top-right chrome: zoom controls ────────────────────── */}
        <div className="absolute right-3 top-3 z-10 flex flex-col gap-1.5 sm:right-3.5 sm:top-3.5">
          {[
            { label: "Zoom in", glyph: "+", action: () => applyZoom(zoom * 1.4), disabled: zoom >= MAX_ZOOM },
            { label: "Zoom out", glyph: "−", action: () => applyZoom(zoom / 1.4), disabled: zoom <= MIN_ZOOM },
            { label: "Fit to view", glyph: "⛶", action: resetView, disabled: zoom <= MIN_ZOOM },
          ].map((b) => (
            <button
              key={b.label}
              type="button"
              title={b.label}
              aria-label={b.label}
              disabled={b.disabled}
              onClick={b.action}
              className="flex h-9 w-9 cursor-pointer items-center justify-center rounded-lg border text-[15px] leading-none transition-colors disabled:cursor-default disabled:opacity-35"
              style={{
                borderColor: BORDER,
                color: TEXT_MUTED,
                background: "rgba(19,26,21,0.72)",
                backdropFilter: "blur(10px)",
              }}
              onMouseEnter={(e) => { if (!b.disabled) { e.currentTarget.style.color = TEXT_PRIMARY; e.currentTarget.style.borderColor = ACCENT; } }}
              onMouseLeave={(e) => { e.currentTarget.style.color = TEXT_MUTED; e.currentTarget.style.borderColor = BORDER; }}
            >
              {b.glyph}
            </button>
          ))}
        </div>
      </div>

      {/* ── Bottom chrome: dedicated footer bar — never overlaps graph ── */}
      <div
        className="z-10 flex shrink-0 flex-wrap items-center justify-between gap-x-4 gap-y-1.5 border-t px-3.5 py-2 text-[9.5px] uppercase tracking-[0.1em]"
        style={{
          borderColor: `${BORDER}88`,
          background: "rgba(12, 33, 24, 0.88)",
          color: TEXT_MUTED,
          backdropFilter: "blur(8px)",
        }}
      >
        <span className="flex flex-wrap items-center gap-x-4 gap-y-1">
          <span className="flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-full" style={{ background: TIER_VERIFIED }} />
            Verified (curated)
          </span>
          <span className="flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-full" style={{ background: TIER_COMMUNITY }} />
            Consensus (2+ domains)
          </span>
          <span className="flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-full" style={{ background: TIER_ANECDOTAL }} />
            Anecdotal (1 source)
          </span>
          {hasAnyDisputed && (
            <span className="flex items-center gap-1.5">
              <span className="h-2 w-2 rounded-full" style={{ background: TIER_CONTRADICTED }} />
              Disagreed
            </span>
          )}
        </span>
        <span className="flex flex-wrap items-center gap-x-4 gap-y-1">
          {hiddenClaims > 0 && (
            <span
              className="normal-case italic tracking-normal"
              style={{ color: TIER_VERIFIED, fontFamily: "var(--font-eb-garamond), 'EB Garamond', serif", fontSize: 11 }}
            >
              +{hiddenClaims} more claim{hiddenClaims === 1 ? "" : "s"} in the dossier
            </span>
          )}
          <span
            className="hidden normal-case italic tracking-normal sm:inline"
            style={{ color: TEXT_FAINT, fontFamily: "var(--font-eb-garamond), 'EB Garamond', serif", fontSize: 11 }}
          >
            radial = confidence
          </span>
          <span style={{ fontVariantNumeric: "tabular-nums" }}>
            depth {response.depth} · {response.stats.node_count} {response.stats.node_count === 1 ? "node" : "nodes"}
          </span>
        </span>
      </div>
    </div>
  );
}
