"use client";

import { useEffect, useState } from "react";

import {
  TRUST_TIER_META,
  getSourceKindLabel,
  getTrustTierColor,
  getTrustTierLabel,
  isPrimaryHistorySource,
  isSafeHttpUrl,
  type TrustTier,
  type NeighborhoodResponse,
} from "@/lib/types";
import { formatDate, relativeTime } from "@/lib/time";

// =============================================================================
// SourcesView — every assertion with its source, as a full-width grid.
// =============================================================================

const BG_DEEP = "#0F2A1F";
const BG_SURFACE = "#1F3A2F";
const BORDER = "#2A4A3A";
const TEXT_PRIMARY = "#EDE6D8";
const TEXT_MUTED = "#8B9A8E";
const TEXT_FAINT = "#5A6B5F";
// Gold accent = verified gold; sourced from the one token table.
const ACCENT = TRUST_TIER_META.VERIFIED.color;
const SERIF = "var(--font-eb-garamond), 'EB Garamond', Georgia, serif";
const SANS = "var(--font-inter), Inter, sans-serif";

// Display-only source buckets for the filter bar. "forums" deliberately
// groups live and archived forum sources so a historian can isolate them in
// one click. Unset kinds read as plain web.
type FilterBucket = "all" | "forums" | "lineage" | "web";

const FORUM_BUCKET_KINDS = new Set(["forum_archive", "forum_thread", "archive_text"]);

function bucketOf(kind?: string | null): Exclude<FilterBucket, "all"> {
  if (kind && FORUM_BUCKET_KINDS.has(kind)) return "forums";
  if (kind === "lineage_db") return "lineage";
  return "web";
}

const FILTER_LABELS: Record<Exclude<FilterBucket, "all">, string> = {
  forums: "Forums & Archives",
  lineage: "Lineage DB",
  web: "Web & Wiki",
};

export default function SourcesView({
  response,
}: {
  response: NeighborhoodResponse;
}) {
  const center = response.nodes.find((n) => n.id === response.center_node_id);
  const name = center?.data.name ?? center?.label ?? response.slug;

  // Freshness — same rule as the Report masthead: absent timestamps mean
  // the segment is omitted entirely, never rendered as "Unknown".
  const lastResearched = (center?.data.last_researched as number | null | undefined) ?? null;
  const firstSeen = formatDate(center?.data.first_seen as number | null | undefined);
  const freshness: string[] = [];
  if (lastResearched) freshness.push(`Last researched ${relativeTime(lastResearched)}`);
  if (firstSeen) freshness.push(`First seen ${firstSeen}`);

  const claimNodes = response.nodes.filter((n) => n.type === "Claim");
  const lineageEdges = response.edges.filter((e) => e.type === "CHILD_OF");
  const uniqueUrls = new Set<string>();
  for (const e of lineageEdges) {
    for (const u of e.data?.sources ?? []) uniqueUrls.add(u);
  }

  // Filter buckets — display ordering only, never a trust signal. The bar
  // appears only when claims actually span 2+ buckets, so it never adds
  // chrome to a single-kind trail.
  const bucketCounts: Record<Exclude<FilterBucket, "all">, number> = {
    forums: 0,
    lineage: 0,
    web: 0,
  };
  for (const c of claimNodes) bucketCounts[bucketOf(c.data.source_kind)] += 1;
  const bucketsPresent = (["forums", "lineage", "web"] as const).filter(
    (b) => bucketCounts[b] > 0
  );
  const showFilters = bucketsPresent.length >= 2;

  // The selected bucket is bound to the viewed strain: switching strains
  // resets to "All". Deriving it during render (rather than in an effect)
  // means a stale bucket can never paint, not even for one frame.
  const [filterState, setFilterState] = useState<{ slug: string; bucket: FilterBucket }>({
    slug: response.slug,
    bucket: "all",
  });
  useEffect(() => {
    setFilterState({ slug: response.slug, bucket: "all" });
  }, [response.slug]);
  const selectedBucket: FilterBucket =
    filterState.slug === response.slug ? filterState.bucket : "all";
  const setBucket = (next: FilterBucket) =>
    setFilterState({ slug: response.slug, bucket: next });

  // Belt and braces: a hidden bar, or a bucket holding nothing for the
  // current response, can never strand the reader on an empty list.
  const effectiveBucket: FilterBucket =
    showFilters && (selectedBucket === "all" || bucketCounts[selectedBucket] > 0)
      ? selectedBucket
      : "all";

  // Primary history sources (forums/archives/lineage DBs) sort gently ahead
  // of generic web hits within "All"; ties break by confidence desc, then id.
  // Purely display ordering — trust tiers are untouched.
  const visibleClaims = claimNodes
    .filter((c) => effectiveBucket === "all" || bucketOf(c.data.source_kind) === effectiveBucket)
    .sort((a, b) => {
      const ra = isPrimaryHistorySource(a.data.source_kind as string) ? 0 : 1;
      const rb = isPrimaryHistorySource(b.data.source_kind as string) ? 0 : 1;
      if (ra !== rb) return ra - rb;
      const ca = a.data.confidence ?? 0;
      const cb = b.data.confidence ?? 0;
      if (cb !== ca) return cb - ca;
      return String(a.id).localeCompare(String(b.id));
    });

  return (
    <div className="h-full overflow-y-auto pane-vignette" style={{ background: BG_DEEP }}>
      <div className="mx-auto max-w-[1120px] px-4 pb-16 pt-6 sm:px-8 sm:pb-20 sm:pt-8 xl:px-12">
        {/* Header */}
        <div className="mb-8">
          <div className="mb-2 text-[10px] uppercase tracking-[0.22em]" style={{ color: "#8B6914", fontFamily: SANS }}>
            Source Trail
          </div>
          <h2 className="mb-3 break-words" style={{ fontFamily: SERIF, fontSize: 32, fontWeight: 500, color: TEXT_PRIMARY, lineHeight: 1.05 }}>
            Sources · <span className="italic">{name}</span>
          </h2>
          <div className="text-[13.5px] italic" style={{ fontFamily: SERIF, color: TEXT_MUTED }}>
            {claimNodes.length} assertion{claimNodes.length === 1 ? "" : "s"} on file ·{" "}
            {lineageEdges.length} lineage edge{lineageEdges.length === 1 ? "" : "s"} ·{" "}
            {uniqueUrls.size} unique source URL{uniqueUrls.size === 1 ? "" : "s"}
          </div>
          {freshness.length > 0 && (
            <div
              className="mt-2 text-[10px] uppercase tracking-[0.16em] tabular-nums"
              style={{ color: TEXT_FAINT, fontFamily: SANS }}
            >
              {freshness.join(" · ")}
            </div>
          )}
        </div>

        {showFilters && (
          <div
            className="mb-5 flex flex-wrap items-center gap-2"
            role="group"
            aria-label="Filter sources by kind"
          >
            {([
              ["all", claimNodes.length],
              ["forums", bucketCounts.forums],
              ["lineage", bucketCounts.lineage],
              ["web", bucketCounts.web],
            ] as Array<[FilterBucket, number]>)
              .filter(([b, count]) => b === "all" || count > 0)
              .map(([b, count]) => {
                const active = effectiveBucket === b;
                return (
                  <button
                    key={b}
                    type="button"
                    onClick={() => setBucket(b)}
                    aria-pressed={active}
                    className="cursor-pointer rounded-full border px-3 py-1 text-[9.5px] uppercase tracking-[0.1em] transition-opacity hover:opacity-90"
                    style={{
                      color: active ? TEXT_PRIMARY : TEXT_MUTED,
                      borderColor: active ? ACCENT : BORDER,
                      background: active ? "rgba(31,58,47,0.9)" : "transparent",
                      fontFamily: SANS,
                    }}
                  >
                    {b === "all" ? "All" : FILTER_LABELS[b]}{" "}
                    <span className="tabular-nums">{count}</span>
                  </button>
                );
              })}
          </div>
        )}

        {claimNodes.length === 0 && (
          <div style={{ color: TEXT_FAINT, fontSize: 14, fontFamily: SERIF }}>
            No sourced claims recorded for this strain yet.
          </div>
        )}

        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          {visibleClaims.map((c) => {
            const tier: TrustTier | undefined = c.data.trust_tier;
            const color = getTrustTierColor(tier);
            const url = (c.data.source_url as string) || "";
            const excerpt = (c.data.excerpt as string) || "";
            const waybackUrl = (c.data.wayback_url as string) || "";
            const sourceKind = (c.data.source_kind as string) || null;
            const sourceKindLabel = getSourceKindLabel(sourceKind);
            const authorHandle = (c.data.author_handle as string) || null;
            const publishedAt = (c.data.published_at as string) || null;
            const primaryHistory = isPrimaryHistorySource(sourceKind);
            return (
              <article
                key={c.id}
                className="flex flex-col rounded-xl border p-5"
                style={{ background: BG_SURFACE, borderColor: BORDER }}
              >
                <div className="mb-3 flex flex-wrap items-center gap-2">
                  {tier && (
                    <span
                      className="rounded border px-1.5 py-0.5 text-[8px] uppercase tracking-[0.06em]"
                      style={{ color, borderColor: `${color}60`, fontFamily: SANS }}
                    >
                      {getTrustTierLabel(tier)}
                    </span>
                  )}
                  {sourceKindLabel && (
                    <span
                      className="rounded border px-1.5 py-0.5 text-[8px] uppercase tracking-[0.06em]"
                      style={{
                        color: primaryHistory ? TEXT_PRIMARY : TEXT_MUTED,
                        borderColor: BORDER,
                        fontFamily: SANS,
                      }}
                      title="How this source was classified"
                    >
                      {sourceKindLabel}
                    </span>
                  )}
                  <span className="text-[9.5px] uppercase tracking-[0.1em]" style={{ color: TEXT_MUTED, fontFamily: SANS }}>
                    {(c.data.type as string) || "LINEAGE"} ·{" "}
                    <span className="tabular-nums">{Math.round((c.data.confidence ?? 0.5) * 100)}%</span>
                  </span>
                </div>
                {(authorHandle || publishedAt) && (
                  <div className="mb-2.5 text-[9.5px]" style={{ color: TEXT_FAINT, fontFamily: SANS }}>
                    {authorHandle ? `by ${authorHandle}` : ""}
                    {authorHandle && publishedAt ? " · " : ""}
                    {publishedAt ?? ""}
                  </div>
                )}
                <div className="mb-2.5" style={{ fontFamily: SERIF, fontSize: 17.5, color: TEXT_PRIMARY, lineHeight: 1.35 }}>
                  {String(c.data.value ?? c.label)}
                </div>
                {excerpt && (
                  <div className="mb-3 text-[12.5px] italic leading-relaxed" style={{ fontFamily: SERIF, color: TEXT_MUTED }}>
                    “{excerpt}”
                  </div>
                )}
                {url ? (
                  <div className="mt-auto flex flex-col gap-1">
                    {isSafeHttpUrl(url) ? (
                      <a
                        href={url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="break-all text-[11.5px] underline underline-offset-2 hover:opacity-80"
                        style={{ color: ACCENT, fontFamily: SANS }}
                      >
                        {url}
                      </a>
                    ) : (
                      // Non-HTTP(S) pseudo-URL (e.g. a provider answer): shown
                      // verbatim as text, never as a clickable link.
                      <span className="break-all text-[11.5px]" style={{ color: TEXT_MUTED, fontFamily: SANS }}>
                        {url}
                      </span>
                    )}
                    {isSafeHttpUrl(waybackUrl) && waybackUrl !== url && (
                      <a
                        href={waybackUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        title="Archived copy captured by the Wayback Machine"
                        className="break-all text-[10px] underline underline-offset-2 hover:opacity-80"
                        style={{ color: TEXT_MUTED, fontFamily: SANS }}
                      >
                        Archived copy ↗
                      </a>
                    )}
                  </div>
                ) : (
                  <span className="mt-auto text-[11px]" style={{ color: TEXT_FAINT, fontFamily: SANS }}>
                    No source URL recorded
                  </span>
                )}
              </article>
            );
          })}
        </div>
      </div>
    </div>
  );
}
