"use client";

import { useCallback, useEffect, useMemo, useState } from "react";

import {
  fetchPendingParents,
  quarantineObservation,
  resolvePendingParent,
  searchStrains,
  type StrainSearchMatch,
} from "@/lib/api-client";
import { relativeTime } from "@/lib/time";
import {
  TRUST_TIER_META,
  isSafeHttpUrl,
  sourceDomain,
  type PendingParentEntry,
  type PendingParentsResponse,
} from "@/lib/types";

// =============================================================================
// PendingParentsDrawer — human review queue for the unresolved-parent gate
// (GET /graph/parents/pending, POST /graph/parents/{slug}/resolve).
//
// Observations naming a parent the KB has never seen are gated rather than
// materialized into bogus nodes. Here a curator inspects the raw excerpts and
// either approves a real cultivar, aliases a spelling variant onto an existing
// strain, or quarantines a scraped prose artifact — raw rows stay append-only.
// =============================================================================

const DRAWER_BG = "#0F2A1F";
const CARD_BG = "#153226";
const DRAWER_BORDER = "#2A4A3A";
const TEXT_PRIMARY = "#EDE6D8";
const TEXT_MUTED = "#8B9A8E";
const TEXT_FAINT = "#5A6B5F";
const ACCENT = TRUST_TIER_META.VERIFIED.color;
const COMMUNITY = TRUST_TIER_META.COMMUNITY_CONSENSUS.color;
const CONTRADICTED = TRUST_TIER_META.CONTRADICTED.color;
const SANS = "var(--font-inter), Inter, sans-serif";
const SERIF = "var(--font-eb-garamond), 'EB Garamond', Georgia, serif";

export default function PendingParentsDrawer({
  open,
  initialChildFilter = null,
  onClose,
  onResolved,
  onNavigateStrain,
}: {
  open: boolean;
  initialChildFilter?: string | null;
  onClose: () => void;
  onResolved: () => void;
  onNavigateStrain?: (slug: string) => void;
}) {
  const [data, setData] = useState<PendingParentsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [filterText, setFilterText] = useState("");
  const [childFilter, setChildFilter] = useState<string | null>(initialChildFilter);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    setError(null);
    fetchPendingParents(200)
      .then((res) => setData(res))
      .catch((e: unknown) => {
        setError(e instanceof Error ? e.message : "Could not load pending parents");
      })
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    if (!open) return;
    setChildFilter(initialChildFilter ?? null);
    setNotice(null);
    load();
  }, [open, initialChildFilter, load]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  const sortedFiltered = useMemo(() => {
    const items = [...(data?.parents ?? [])];
    items.sort(
      (a, b) =>
        b.observationCount - a.observationCount ||
        a.parentSlug.localeCompare(b.parentSlug)
    );
    const q = filterText.trim().toLowerCase();
    return items.filter((p) => {
      if (
        childFilter &&
        !p.children.some((c) => c.childSlug.toLowerCase() === childFilter.toLowerCase())
      ) {
        return false;
      }
      if (!q) return true;
      return (
        p.parentName.toLowerCase().includes(q) ||
        p.parentSlug.toLowerCase().includes(q) ||
        p.children.some((c) => c.childSlug.toLowerCase().includes(q))
      );
    });
  }, [data, filterText, childFilter]);

  if (!open) return null;

  const handleActionComplete = (message: string) => {
    setNotice(message);
    load();
    onResolved();
  };

  return (
    <div
      className="fixed inset-0 z-50"
      role="dialog"
      aria-modal="true"
      aria-label="Pending parent review queue"
    >
      <button
        type="button"
        aria-label="Close pending parents queue"
        onClick={onClose}
        className="absolute inset-0 h-full w-full cursor-default bg-black/55"
        style={{ border: "none" }}
      />

      <aside
        className="absolute right-0 top-0 flex h-full w-full max-w-[520px] flex-col border-l shadow-2xl"
        style={{ background: DRAWER_BG, borderColor: DRAWER_BORDER, fontFamily: SANS }}
      >
        <div
          className="flex shrink-0 items-center justify-between border-b px-5 py-3"
          style={{ borderColor: DRAWER_BORDER }}
        >
          <div>
            <div
              className="text-[10px] uppercase tracking-[0.18em]"
              style={{ color: ACCENT }}
            >
              Unresolved-parent gate
            </div>
            <div className="mt-0.5 text-[12px]" style={{ color: TEXT_MUTED }}>
              {data
                ? `${data.totalParents} candidate parent${data.totalParents === 1 ? "" : "s"} · ${data.totalObservations} gated observation${data.totalObservations === 1 ? "" : "s"}`
                : "Reviewing gated parent observations"}
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close pending parents queue"
            className="cursor-pointer rounded-md border px-2 py-0.5 text-[13px] leading-tight"
            style={{
              color: TEXT_MUTED,
              borderColor: DRAWER_BORDER,
              background: "transparent",
            }}
          >
            ✕
          </button>
        </div>

        {/* Filter bar */}
        <div
          className="flex shrink-0 flex-wrap items-center gap-2 border-b px-5 py-3"
          style={{ borderColor: DRAWER_BORDER }}
        >
          <input
            type="text"
            value={filterText}
            onChange={(e) => setFilterText(e.target.value)}
            placeholder="Filter by parent or child strain…"
            className="min-w-0 flex-1 rounded-lg border bg-[#12241B] px-3 py-1.5 text-[12px] outline-none focus:border-[var(--accent)]"
            style={{ borderColor: DRAWER_BORDER, color: TEXT_PRIMARY }}
          />
          {childFilter && (
            <button
              type="button"
              onClick={() => setChildFilter(null)}
              className="cursor-pointer rounded-full border px-2.5 py-1 text-[10px] uppercase tracking-[0.08em]"
              style={{ borderColor: ACCENT, color: ACCENT, background: "transparent" }}
            >
              Child: {childFilter} ×
            </button>
          )}
        </div>

        <div className="flex-1 overflow-y-auto px-5 py-4">
          <p className="mb-4 text-[11.5px] leading-relaxed" style={{ color: TEXT_MUTED }}>
            Observations naming parents the KB has never seen stay gated out of the
            graph until you approve a real cultivar, alias a spelling variant onto an
            existing strain, or quarantine scraped prose.
          </p>

          {notice && (
            <div
              className="mb-4 rounded-lg border px-3 py-2 text-[11.5px]"
              style={{
                borderColor: `${COMMUNITY}66`,
                background: "rgba(45,212,191,0.08)",
                color: TEXT_PRIMARY,
              }}
            >
              {notice}
            </div>
          )}

          {loading && !data && (
            <div className="py-8 text-center text-[12px]" style={{ color: TEXT_MUTED }}>
              Loading pending parents…
            </div>
          )}

          {error && (
            <div
              className="rounded-lg border px-3 py-2 text-[11.5px]"
              style={{ borderColor: `${CONTRADICTED}66`, color: CONTRADICTED }}
            >
              {error}
            </div>
          )}

          {!loading && !error && sortedFiltered.length === 0 && (
            <div
              className="rounded-xl border p-6 text-center text-[12px]"
              style={{ borderColor: DRAWER_BORDER, color: TEXT_MUTED }}
            >
              {childFilter || filterText
                ? "No pending parents match this filter."
                : "No unresolved parent observations waiting for review."}
            </div>
          )}

          <div className="flex flex-col gap-3">
            {sortedFiltered.map((entry) => (
              <PendingParentCard
                key={entry.parentSlug}
                entry={entry}
                onDone={handleActionComplete}
                onNavigateStrain={onNavigateStrain}
              />
            ))}
          </div>
        </div>
      </aside>
    </div>
  );
}

function PendingParentCard({
  entry,
  onDone,
  onNavigateStrain,
}: {
  entry: PendingParentEntry;
  onDone: (message: string) => void;
  onNavigateStrain?: (slug: string) => void;
}) {
  const [mode, setMode] = useState<"idle" | "approve" | "alias">("idle");
  const [displayName, setDisplayName] = useState(entry.parentName);
  const [aliasQuery, setAliasQuery] = useState("");
  const [aliasMatches, setAliasMatches] = useState<StrainSearchMatch[]>([]);
  const [searchingAlias, setSearchingAlias] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [showObs, setShowObs] = useState(false);

  const uniqueChildren = Array.from(
    new Set(entry.children.map((c) => c.childSlug))
  );

  useEffect(() => {
    if (mode !== "alias") return;
    const q = aliasQuery.trim();
    if (!q) {
      setAliasMatches([]);
      return;
    }
    const timer = setTimeout(() => {
      setSearchingAlias(true);
      searchStrains(q, 6)
        .then((r) => setAliasMatches(r.matches))
        .catch(() => setAliasMatches([]))
        .finally(() => setSearchingAlias(false));
    }, 150);
    return () => clearTimeout(timer);
  }, [mode, aliasQuery]);

  const handleApprove = async () => {
    setBusy(true);
    setErr(null);
    try {
      const res = await resolvePendingParent(entry.parentSlug, {
        name: displayName.trim() || entry.parentName,
      });
      onDone(
        `Approved "${res.displayName}" — released ${res.resolvedObservations} observation${res.resolvedObservations === 1 ? "" : "s"}.`
      );
    } catch (e: unknown) {
      setErr(e instanceof Error ? e.message : "Could not approve parent");
    } finally {
      setBusy(false);
    }
  };

  const handleAlias = async (target: StrainSearchMatch) => {
    setBusy(true);
    setErr(null);
    try {
      const res = await resolvePendingParent(entry.parentSlug, {
        aliasOf: target.slug,
      });
      onDone(
        `Aliased "${entry.parentSlug}" → ${res.displayName} — released ${res.resolvedObservations} observation${res.resolvedObservations === 1 ? "" : "s"}.`
      );
    } catch (e: unknown) {
      setErr(e instanceof Error ? e.message : "Could not alias parent");
    } finally {
      setBusy(false);
    }
  };

  const handleQuarantineAll = async () => {
    if (
      !window.confirm(
        `Quarantine all ${entry.observationCount} gated observation(s) citing "${entry.parentName}"? The raw rows stay on file, marked as human-quarantined.`
      )
    ) {
      return;
    }
    setBusy(true);
    setErr(null);
    try {
      await Promise.all(
        entry.children.map((obs) =>
          quarantineObservation(obs.childSlug, entry.parentSlug, obs.sourceUrl, true)
        )
      );
      onDone(
        `Quarantined ${entry.observationCount} observation${entry.observationCount === 1 ? "" : "s"} citing "${entry.parentName}".`
      );
    } catch (e: unknown) {
      setErr(e instanceof Error ? e.message : "Quarantine failed");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="rounded-xl border p-3.5"
      style={{ background: CARD_BG, borderColor: DRAWER_BORDER }}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div
            className="truncate text-[19px] italic leading-tight"
            style={{ color: TEXT_PRIMARY, fontFamily: SERIF }}
          >
            {entry.parentName}
          </div>
          <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px]" style={{ color: TEXT_FAINT }}>
            <span className="font-mono">{entry.parentSlug}</span>
            <span>·</span>
            <span style={{ color: TEXT_MUTED }}>
              {entry.observationCount} obs
            </span>
          </div>
        </div>
        <button
          type="button"
          onClick={() => setShowObs((v) => !v)}
          className="shrink-0 cursor-pointer rounded border px-2 py-0.5 text-[9.5px] uppercase tracking-[0.08em]"
          style={{ borderColor: DRAWER_BORDER, color: TEXT_MUTED, background: "transparent" }}
        >
          {showObs ? "Hide quotes" : "Quotes"}
        </button>
      </div>

      {/* Cited by children */}
      <div className="mt-2 flex flex-wrap items-center gap-1.5">
        <span className="text-[9px] uppercase tracking-[0.12em]" style={{ color: TEXT_FAINT }}>
          Cited by
        </span>
        {uniqueChildren.map((child) => (
          <button
            key={child}
            type="button"
            onClick={() => onNavigateStrain?.(child)}
            className="cursor-pointer rounded-full border px-2 py-0.5 text-[10px] hover:opacity-85"
            style={{ borderColor: DRAWER_BORDER, color: TEXT_PRIMARY, background: "#12241B" }}
          >
            {child}
          </button>
        ))}
      </div>

      {/* Sample excerpts */}
      {showObs && (
        <div
          className="mt-2.5 flex flex-col gap-2 border-t pt-2.5"
          style={{ borderColor: DRAWER_BORDER }}
        >
          {entry.children.map((obs, idx) => (
            <div key={`${obs.childSlug}-${obs.sourceUrl}-${idx}`} className="text-[11px]">
              <div className="italic leading-relaxed" style={{ color: TEXT_MUTED }}>
                {obs.excerpt ? `“${obs.excerpt}”` : "No excerpt recorded"}
              </div>
              <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[9.5px]" style={{ color: TEXT_FAINT }}>
                <span>for {obs.childSlug}</span>
                <span>·</span>
                {isSafeHttpUrl(obs.sourceUrl) ? (
                  <a
                    href={obs.sourceUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="underline underline-offset-2"
                    style={{ color: ACCENT }}
                  >
                    {sourceDomain(obs.sourceUrl)}
                  </a>
                ) : (
                  <span>{obs.sourceUrl}</span>
                )}
                <span>· {relativeTime(obs.observedAt)}</span>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Actions */}
      <div className="mt-3 flex flex-wrap items-center gap-1.5">
        {onNavigateStrain && (
          <button
            type="button"
            disabled={busy}
            onClick={() => onNavigateStrain(entry.parentName)}
            title={`Research ${entry.parentName} live on the open web`}
            className="cursor-pointer rounded-md border px-2.5 py-1 text-[9.5px] font-semibold uppercase tracking-[0.1em] transition-colors hover:opacity-90 disabled:opacity-50"
            style={{ borderColor: `${COMMUNITY}88`, color: COMMUNITY, background: `${COMMUNITY}14` }}
          >
            Research live ↗
          </button>
        )}
        <button
          type="button"
          disabled={busy}
          onClick={() => setMode(mode === "approve" ? "idle" : "approve")}
          className="cursor-pointer rounded-md px-2.5 py-1 text-[9.5px] font-semibold uppercase tracking-[0.1em] disabled:opacity-50"
          style={{
            background: mode === "approve" ? COMMUNITY : ACCENT,
            color: "#0F2A1F",
          }}
        >
          Approve as strain
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => {
            setMode(mode === "alias" ? "idle" : "alias");
            setAliasQuery(entry.parentName);
          }}
          className="cursor-pointer rounded-md border px-2.5 py-1 text-[9.5px] uppercase tracking-[0.1em] disabled:opacity-50"
          style={{ borderColor: DRAWER_BORDER, color: TEXT_PRIMARY, background: "transparent" }}
        >
          Alias to existing
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={handleQuarantineAll}
          className="ml-auto cursor-pointer rounded-md border px-2 py-1 text-[9.5px] uppercase tracking-[0.08em] disabled:opacity-50"
          style={{ borderColor: `${CONTRADICTED}55`, color: CONTRADICTED, background: "transparent" }}
        >
          Quarantine
        </button>
      </div>

      {/* Inline Approve panel */}
      {mode === "approve" && (
        <div
          className="mt-2.5 flex items-center gap-2 border-t pt-2.5"
          style={{ borderColor: DRAWER_BORDER }}
        >
          <input
            type="text"
            value={displayName}
            onChange={(e) => setDisplayName(e.target.value)}
            placeholder="Canonical display name"
            className="min-w-0 flex-1 rounded-md border bg-[#12241B] px-2.5 py-1 text-[12px] outline-none focus:border-[var(--accent)]"
            style={{ borderColor: DRAWER_BORDER, color: TEXT_PRIMARY }}
          />
          <button
            type="button"
            disabled={busy}
            onClick={handleApprove}
            className="cursor-pointer rounded-md px-3 py-1 text-[10px] font-semibold uppercase tracking-[0.1em] disabled:opacity-50"
            style={{ background: COMMUNITY, color: "#0F2A1F" }}
          >
            {busy ? "Saving…" : "Confirm"}
          </button>
        </div>
      )}

      {/* Inline Alias panel */}
      {mode === "alias" && (
        <div
          className="mt-2.5 border-t pt-2.5"
          style={{ borderColor: DRAWER_BORDER }}
        >
          <input
            type="text"
            value={aliasQuery}
            onChange={(e) => setAliasQuery(e.target.value)}
            placeholder="Search existing KB strain to alias onto…"
            className="w-full rounded-md border bg-[#12241B] px-2.5 py-1 text-[12px] outline-none focus:border-[var(--accent)]"
            style={{ borderColor: DRAWER_BORDER, color: TEXT_PRIMARY }}
          />
          {searchingAlias && (
            <div className="mt-1.5 text-[10.5px]" style={{ color: TEXT_FAINT }}>
              Searching…
            </div>
          )}
          {!searchingAlias && aliasMatches.length > 0 && (
            <div className="mt-1.5 flex flex-col gap-1">
              {aliasMatches.map((m) => (
                <button
                  key={m.slug}
                  type="button"
                  disabled={busy}
                  onClick={() => handleAlias(m)}
                  className="flex w-full cursor-pointer items-center justify-between rounded-md border px-2.5 py-1.5 text-left text-[11.5px] hover:border-[var(--accent)] disabled:opacity-50"
                  style={{ borderColor: DRAWER_BORDER, background: "#12241B", color: TEXT_PRIMARY }}
                >
                  <span>
                    {m.name}{" "}
                    <span className="font-mono text-[10px]" style={{ color: TEXT_FAINT }}>
                      ({m.slug})
                    </span>
                  </span>
                  <span className="text-[9.5px] uppercase tracking-[0.08em]" style={{ color: COMMUNITY }}>
                    Alias →
                  </span>
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      {err && (
        <div className="mt-2 text-[10.5px]" style={{ color: CONTRADICTED }}>
          {err}
        </div>
      )}
    </div>
  );
}
