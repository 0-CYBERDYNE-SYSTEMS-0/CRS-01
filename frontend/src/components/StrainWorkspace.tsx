"use client";

import { useState, useCallback, useEffect, useRef, Suspense, type ReactNode } from "react";
import { useSearchParams } from "next/navigation";
import {
  fetchGraphStats,
  fetchHealth,
  fetchNeighborhood,
  fetchPendingParents,
  fetchResearchByStrain,
  submitResearch,
  listStrains,
  type ResearchSource,
  type StrainListItem,
  type StrainSearchMatch,
  type ResearchSubmitResponse,
  type NeighborhoodFetchError,
  type NeighborhoodSuggestion,
} from "@/lib/api-client";
import GraphCanvas from "@/components/GraphCanvas";
import NodeDetailCard from "@/components/NodeDetailCard";
import PendingParentsDrawer from "@/components/PendingParentsDrawer";
import ReportView from "@/components/ReportView";
import ResearchingPanel from "@/components/ResearchingPanel";
import SearchAutocomplete from "@/components/SearchAutocomplete";
import SuggestionChips from "@/components/SuggestionChips";
import EmptyState from "@/components/EmptyState";
import ViewSwitcher, { type CanvasView } from "@/components/ViewSwitcher";
import MethodologyDrawer from "@/components/MethodologyDrawer";
import SubjectRail from "@/components/SubjectRail";
import type {
  GraphStatsResponse,
  HealthStatus,
  LineageClaim,
  PendingParentsResponse,
  StageInfo,
  NeighborhoodResponse,
  TrustTier,
} from "@/lib/types";
import { getTrustTierColor, getTrustTierLabel } from "@/lib/types";

const DEFAULT_STRAIN = "gmo";
const SUGGESTION_LIMIT = 6;

/** Pick clean, grower-useful strains for the toolbar TRY chips — prefer
 * VERIFIED / COMMUNITY_CONSENSUS and non-contradicted strains with evidence
 * over broken/0-confidence/contradicted entries. */
function selectCleanSuggestions(items: StrainListItem[]): StrainListItem[] {
  const rank = (s: StrainListItem): number => {
    if (s.trust_tier === "VERIFIED") return 0;
    if (s.trust_tier === "COMMUNITY_CONSENSUS") return 1;
    if (s.trust_tier === "ANECDOTAL" && s.confidence > 0) return 2;
    if (s.trust_tier === "CONTRADICTED") return 4;
    return 3;
  };
  const clean = items.filter(
    (s) =>
      !s.slug.includes("--") &&
      !/^(as-|of-|related-|different-|two-dog|cookietype|u-v-w|y-z)/i.test(s.slug)
  );
  const pool = clean.length >= SUGGESTION_LIMIT ? clean : items;
  return [...pool]
    .sort((a, b) => rank(a) - rank(b) || b.confidence - a.confidence || a.name.localeCompare(b.name))
    .slice(0, SUGGESTION_LIMIT);
}

// =============================================================================
// StrainWorkspace — the interactive CRS-01 workspace (client component).
//
// This is the entire previous `app/page.tsx` body, moved out verbatim so that
// `app/page.tsx` can stay a Server Component and export `generateMetadata` for
// shareable per-strain OpenGraph / Twitter cards. Every behavior, ref, and
// cleanup here is unchanged: the URL-synced strain/view state, the research
// generation guard, the phone rail focus trap, and the outage-vs-404 split.
// =============================================================================

export default function StrainWorkspace() {
  return (
    <Suspense
      fallback={
        <div className="flex min-h-screen items-center justify-center text-[var(--text-muted)]">
          Loading…
        </div>
      }
    >
      <WorkspaceInner />
    </Suspense>
  );
}

function WorkspaceInner() {
  const searchParams = useSearchParams();

  // ── Strain the canvas is currently showing ─────────────────────────
  const [activeStrain, setActiveStrain] = useState<string>(
    () => searchParams.get("strain")?.trim() || DEFAULT_STRAIN
  );

  // ── Search bar input (controlled, separate from activeStrain) ───────
  const [searchValue, setSearchValue] = useState<string>(
    () => searchParams.get("strain")?.trim() || ""
  );

  // ── Canvas data state ──────────────────────────────────────────────
  const [neighborhood, setNeighborhood] = useState<NeighborhoodResponse | null>(null);
  const [neighborhoodLoading, setNeighborhoodLoading] = useState(false);
  const [neighborhoodError, setNeighborhoodError] = useState<string | null>(null);
  // Set only when the fetch failed for a reason OTHER than "not in the KB":
  // an HTTP 5xx, a 4xx that is not 404, or no response at all. Kept separate
  // from neighborhoodError (a genuine 404) so the UI never tells the tester
  // "we have no record for X" when the backend is simply unreachable.
  const [neighborhoodOutage, setNeighborhoodOutage] = useState<string | null>(null);
  const [notFoundSuggestions, setNotFoundSuggestions] = useState<
    NeighborhoodSuggestion[] | null
  >(null);

  // ── Active view tab (Graph · Dossier) ────────────────────────────
  const [view, setView] = useState<CanvasView>(() => {
    return searchParams.get("view") === "report" ? "report" : "graph";
  });

  // ── Methodology drawer (the "?" beside the view tabs) ──────────────
  const [methodologyOpen, setMethodologyOpen] = useState(false);

  // ── Pending-parent gate drawer + live count ────────────────────────
  const [pendingDrawerOpen, setPendingDrawerOpen] = useState(false);
  const [pendingChildFilter, setPendingChildFilter] = useState<string | null>(null);
  const [pendingData, setPendingData] = useState<PendingParentsResponse | null>(null);

  // ── System health popover (⚙ button) ───────────────────────────────
  const [healthOpen, setHealthOpen] = useState(false);
  const [graphStats, setGraphStats] = useState<GraphStatsResponse | null>(null);

  // Phone sheet for the strain rail. Desktop keeps the rail in the column;
  // below md the same body opens from the peek bar (and on node select).
  const [railSheetOpen, setRailSheetOpen] = useState(false);
  const narrow = useIsNarrow();

  // ── Selected wheel node — its detail card renders in the rail ──────
  const [selectedId, setSelectedId] = useState<string | null>(null);

  // ── Bumped by curation actions (quarantine / review) so the
  //    neighborhood — and every derived tier on it — visibly recomputes.
  const [kbVersion, setKbVersion] = useState(0);
  const refreshKb = useCallback(() => setKbVersion((v) => v + 1), []);

  // ── Research generation guard ──────────────────────────────────────
  // Every research run captures a sequence number and the strain it was
  // started for. A response is applied only when it is still the newest run
  // AND the tester is still on that strain — so a slow run for a strain the
  // user already navigated away from can never overwrite the active one.
  const researchSeqRef = useRef(0);
  const activeStrainRef = useRef(activeStrain);
  // Guard against re-entrant runs without depending on the `researching`
  // state value, which would freeze the callback's closure.
  const researchingRef = useRef(false);

  // Declared before every effect that reads these refs, so a fetch starting
  // in this commit already sees the new strain; the sequence bump makes any
  // in-flight research for the previous strain stale immediately.
  useEffect(() => {
    activeStrainRef.current = activeStrain;
    researchSeqRef.current += 1;
  }, [activeStrain]);

  // ── Sync ?view= in the URL when the tab changes ──────────────────
  useEffect(() => {
    const url = new URL(window.location.href);
    if (view !== "graph") {
      url.searchParams.set("view", view);
    } else {
      url.searchParams.delete("view");
    }
    window.history.replaceState(null, "", url.toString());
  }, [view]);

  useEffect(() => {
    if (!railSheetOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setRailSheetOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [railSheetOpen]);

  useEffect(() => {
    if (view !== "graph") setRailSheetOpen(false);
  }, [view]);

  // ── Research state — auto-triggered on unknown strains ─────────────
  // Claims speak the ONE research lineage-claim shape, whether they came
  // from a live run or the ledger's by-strain read.
  const [researchClaims, setResearchClaims] = useState<LineageClaim[] | null>(null);
  const [researchSources, setResearchSources] = useState<ResearchSource[]>([]);
  const [researching, setResearching] = useState(false);
  const [researchError, setResearchError] = useState<string | null>(null);
  const [researchLlmError, setResearchLlmError] = useState<string | null>(null);
  const [researchProvider, setResearchProvider] = useState<string | null>(null);
  const [researchFromLedger, setResearchFromLedger] = useState(false);
  const [researchStages, setResearchStages] = useState<StageInfo[] | null>(null);
  const [panelOpen, setPanelOpen] = useState(false);

  // ── Health / status ────────────────────────────────────────────────
  const [healthStatus, setHealthStatus] = useState<HealthStatus | null>(null);

  // ── Suggestion chips in the toolbar ────────────────────────────────
  const [suggestions, setSuggestions] = useState<StrainListItem[] | null>(null);

  // ── Sync ?strain= in the URL when activeStrain changes ─────────────
  useEffect(() => {
    const url = new URL(window.location.href);
    if (activeStrain && activeStrain !== DEFAULT_STRAIN) {
      url.searchParams.set("strain", activeStrain);
    } else {
      url.searchParams.delete("strain");
    }
    window.history.replaceState(null, "", url.toString());
  }, [activeStrain]);

  // ── Reset research + selection state when strain changes ─────────
  useEffect(() => {
    setResearchClaims(null);
    setResearchSources([]);
    setResearching(false);
    // Clear the in-flight guard too, so a new strain can start research
    // immediately instead of being blocked by the previous strain's run.
    researchingRef.current = false;
    setResearchError(null);
    setResearchLlmError(null);
    setResearchProvider(null);
    setResearchFromLedger(false);
    setResearchStages(null);
    setPanelOpen(false);
    setNotFoundSuggestions(null);
    setNeighborhoodOutage(null);
    setSelectedId(null);
  }, [activeStrain]);

  // ── Fetch the neighborhood whenever activeStrain changes ───────────
  useEffect(() => {
    if (!activeStrain) return;
    let cancelled = false;
    setNeighborhoodLoading(true);
    setNeighborhoodError(null);
    setNeighborhoodOutage(null);
    setNotFoundSuggestions(null);

    fetchNeighborhood(activeStrain, 2)
      .then((r) => {
        if (cancelled) return;
        setNeighborhood(r);
        setNeighborhoodOutage(null);
        // Sync direct ?strain=<slug> loads to the human-readable display name
        // in the search bar instead of showing a raw slug like "gmo".
        const centerNode = r.nodes.find((n) => n.id === r.center_node_id);
        const centerDisplay = String(centerNode?.data.name ?? centerNode?.label ?? "").trim();
        if (centerDisplay) {
          setSearchValue((prev) => {
            const p = prev.trim().toLowerCase();
            if (p && (p === activeStrain.trim().toLowerCase() || p === r.slug.toLowerCase())) {
              return centerDisplay;
            }
            return prev;
          });
        }
        // Hydrate ledger research claims for loaded KB strains too so
        // SubjectRail never falsely displays "No web research runs yet".
        fetchResearchByStrain(r.slug)
          .then((r2) => {
            if (cancelled) return;
            if (r2.claims && r2.claims.length > 0) {
              setResearchClaims((prev) =>
                prev && prev.length > 0 ? prev : r2.claims.map((row) => row.claim)
              );
              setResearchFromLedger((prev) => prev || true);
              setResearchProvider((prev) => prev ?? "ledger");
            }
          })
          .catch(() => { /* best-effort */ });
      })
      .catch((e: NeighborhoodFetchError) => {
        if (cancelled) return;
        setNeighborhood(null);

        // ONLY a real 404 means "this strain is not in the KB yet". A 5xx,
        // another 4xx, or an unreachable backend is an outage: surface it
        // honestly and never fall through to the "no record" story — and
        // never auto-research against a backend that is down.
        if (e.status !== 404) {
          setNeighborhoodError(null);
          setNotFoundSuggestions(null);
          setNeighborhoodOutage(
            e.message || "The CRS-01 backend is unavailable."
          );
          return;
        }

        setNeighborhoodOutage(null);
        const suggs = e.suggestions || [];
        setNotFoundSuggestions(suggs.length ? suggs : null);

        // Phase B: the research ledger may already hold claims for this
        // strain — same lineage-claim shape a live run produces.
        fetchResearchByStrain(activeStrain)
          .then((r2) => {
            if (cancelled) return;
            if (r2.claims && r2.claims.length > 0) {
              setResearchClaims(r2.claims.map((row) => row.claim));
              setResearchFromLedger(true);
              setResearchProvider("ledger");
            }
          })
          .catch(() => { /* best-effort */ });

        // ── Auto-trigger research — no button click required. The
        // researchingRef guard inside performResearch makes re-entrant
        // calls (effect re-runs while a run is in flight) no-ops. ──────
        setNeighborhoodError(e.message || "Could not load strain");
        performResearch(activeStrain);
      })
      .finally(() => {
        if (!cancelled) setNeighborhoodLoading(false);
      });

    return () => {
      cancelled = true;
    };
    // performResearch is a refs-only, identity-stable callback (useCallback([]))
    // declared below this effect, so it cannot be listed here; its sequence +
    // strain guard no-ops stale re-entry instead.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeStrain, kbVersion]);

  // ── Fetch health + graph stats on mount & refresh ──────────────────
  useEffect(() => {
    fetchHealth()
      .then(setHealthStatus)
      .catch(() =>
        setHealthStatus({
          status: "error",
          version: "0.1.0",
          timestamp: new Date().toISOString(),
        })
      );
    fetchGraphStats().then(setGraphStats).catch(() => {});
  }, [kbVersion]);

  // ── Fetch pending-parent review queue count ────────────────────────
  useEffect(() => {
    let cancelled = false;
    fetchPendingParents(200)
      .then((r) => {
        if (!cancelled) setPendingData(r);
      })
      .catch(() => {
        if (!cancelled) setPendingData(null);
      });
    return () => {
      cancelled = true;
    };
  }, [kbVersion]);

  // ── Fetch suggestion chips on mount & refresh ──────────────────────
  useEffect(() => {
    let cancelled = false;
    listStrains(80, 0)
      .then((r) => {
        if (cancelled) return;
        setSuggestions(selectCleanSuggestions(r.items));
      })
      .catch(() => {
        if (!cancelled) setSuggestions([]);
      });
    return () => {
      cancelled = true;
    };
  }, [kbVersion]);

  // ── Esc closes the System Status popover ──────────────────────────
  useEffect(() => {
    if (!healthOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setHealthOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [healthOpen]);

  // ── Esc closes the node detail card ────────────────────────────────
  useEffect(() => {
    if (!selectedId) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !e.defaultPrevented) setSelectedId(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selectedId]);

  // ── Core research loop (called automatically + manually) ─────────
  const performResearch = useCallback(
    async (strain: string, maxDepth: number = 1, maxNodes: number = 12) => {
      if (!strain || researchingRef.current) return;

      researchingRef.current = true;
      const seq = ++researchSeqRef.current;
      const target = strain;
      // A response may only be applied while it is still the newest run for
      // the strain the tester is still looking at.
      const isStale = () =>
        seq !== researchSeqRef.current || activeStrainRef.current !== target;

      setResearching(true);
      setResearchError(null);
      setResearchLlmError(null);
      setResearchClaims(null);
      setResearchSources([]);
      setResearchProvider(null);
      setResearchStages(null);

      try {
        const res: ResearchSubmitResponse = await submitResearch(
          strain,
          maxDepth,
          maxNodes
        );
      if (isStale()) return;
      const run = res.run;

      // lineage_claims already speak the one claim shape the panel
      // renders — no mapping, no second format. A missing tier falls
      // back to ANECDOTAL at render time; the frontend never re-derives.
      setResearchClaims(run.lineage_claims);
      setResearchSources(run.sources_visited ?? []);
      setResearchLlmError(run.llm_error ?? null);
      setResearchFromLedger(false);

      setResearchProvider(run.providers_used.join("+"));
      setResearchStages(run.stages || []);
      setPanelOpen(true);

      // If the backend returned a neighborhood from the KB, swap
      // the canvas to it immediately.
      if (res.neighborhood) {
        setNeighborhood(res.neighborhood);
        setNeighborhoodError(null);
        setNeighborhoodOutage(null);
        setNotFoundSuggestions(null);
      } else {
        setNeighborhoodError(`Research completed — ${run.lineage_claims.length} claims, but no graph could be built`);
      }

      // Refresh suggestion chips & pending counts so new evidence appears.
      listStrains(80, 0)
        .then((r) => {
          if (isStale()) return;
          setSuggestions(selectCleanSuggestions(r.items));
        })
        .catch(() => {});
      fetchPendingParents(200)
        .then((r) => {
          if (!isStale()) setPendingData(r);
        })
        .catch(() => {});
      fetchGraphStats()
        .then((s) => {
          if (!isStale()) setGraphStats(s);
        })
        .catch(() => {});
    } catch (e: unknown) {
      if (isStale()) return;
      setResearchError(e instanceof Error ? e.message : "Research failed");
      setNeighborhoodError(e instanceof Error ? e.message : "Could not load strain");
    } finally {
      // Only the run that still owns the active strain may clear the guard;
      // otherwise a stale run settling would unblock a newer one mid-flight.
      if (!isStale()) {
        researchingRef.current = false;
        setResearching(false);
      }
    }
  }, []);

  // ── Handlers ───────────────────────────────────────────────────────
  const handleSearchSubmit = useCallback(
    (override?: string) => {
      const q = (override ?? searchValue).trim();
      if (!q) return;
      setSearchValue(q);
      setActiveStrain(q);
    },
    [searchValue]
  );

  const handleSuggestion = useCallback(
    (slug: string) => {
      const found = suggestions?.find((s) => s.slug === slug);
      setSearchValue(found?.name ?? slug);
      setActiveStrain(slug);
    },
    [suggestions]
  );

  const handleAutocompleteSelect = useCallback((match: StrainSearchMatch) => {
    setSearchValue(match.name || match.slug);
    setActiveStrain(match.slug);
  }, []);

  const handleNavigateStrain = useCallback((slug: string, displayName?: string) => {
    setSearchValue(displayName || slug);
    setActiveStrain(slug);
    setSelectedId(null);
    setRailSheetOpen(false);
  }, []);

  const checkHealth = useCallback(() => {
    setHealthOpen((v) => !v);
    fetchHealth().then(setHealthStatus).catch(() => {
      setHealthStatus({
        status: "error",
        version: "0.1.0",
        timestamp: new Date().toISOString(),
      });
    });
    fetchGraphStats().then(setGraphStats).catch(() => {});
  }, []);

  const openPendingQueue = useCallback((childSlug?: string) => {
    setPendingChildFilter(childSlug ?? null);
    setPendingDrawerOpen(true);
  }, []);

  const handleRetry = useCallback(() => {
    if (!activeStrain) return;
    // Bump the kbVersion nonce — the neighborhood effect re-fetches and,
    // on a 404, re-tries ledger + research for the current strain.
    refreshKb();
  }, [activeStrain, refreshKb]);

  const handleResearchClick = useCallback(() => {
    if (!activeStrain) return;
    setPanelOpen(false);
    performResearch(activeStrain);
  }, [activeStrain, performResearch]);

  const handleResearchDismiss = useCallback(() => {
    setResearchClaims(null);
    setResearchError(null);
    setResearchLlmError(null);
    setResearchProvider(null);
    setResearchStages(null);
    setPanelOpen(false);
  }, []);

  const handleNotfoundSuggestion = useCallback((slug: string) => {
    setSearchValue(slug);
    setActiveStrain(slug);
  }, []);

  // ── Derived rail state ─────────────────────────────────────────────
  const selectedNode =
    neighborhood && selectedId
      ? neighborhood.nodes.find((n) => n.id === selectedId) ?? null
      : null;
  const showResearchPanel =
    view === "graph" &&
    (researching || Boolean(researchError) || (panelOpen && researchClaims !== null));
  const claimCount = researchClaims?.length ?? 0;
  const claimSource = researchFromLedger
    ? "from ledger"
    : researchProvider
    ? `via ${researchProvider}`
    : "researched";

  const openReport = useCallback(() => {
    setRailSheetOpen(false);
    setView("report");
  }, []);

  const handleSelectNode = useCallback((id: string | null) => {
    setSelectedId(id);
    if (id) setRailSheetOpen(true);
  }, []);

  const peekNode =
    selectedNode ??
    neighborhood?.nodes.find((n) => n.id === neighborhood.center_node_id) ??
    null;
  const peekName = String(peekNode?.data.name ?? peekNode?.label ?? activeStrain);
  const peekTier = peekNode?.data.trust_tier as TrustTier | undefined;
  const showRailPeek =
    view === "graph" && (Boolean(neighborhood) || showResearchPanel);
  // Until the viewport is measured, keep the desktop rail mounted (it is
  // CSS-hidden below md) so a phone open does not flash a 340px column.
  // Once we know it is narrow, unmount that copy so the sheet is the only one.
  const mountDesktopRail = narrow !== true;
  const mountMobileSheet = narrow === true && railSheetOpen && view === "graph";

  const pendingForActiveStrain =
    pendingData && neighborhood
      ? pendingData.parents.filter((p) =>
          p.children.some((c) => c.childSlug === neighborhood.slug)
        )
      : [];

  const railBody = showResearchPanel ? (
    <ResearchingPanel
      strain={activeStrain}
      claims={researchClaims ?? []}
      sourcesVisited={researchSources}
      loading={researching}
      error={researchError}
      llmError={researchLlmError}
      provider={researchProvider ?? undefined}
      fromLedger={researchFromLedger}
      stages={researchStages ?? undefined}
      onDismiss={handleResearchDismiss}
      onRetry={handleResearchClick}
    />
  ) : selectedNode && neighborhood ? (
    <NodeDetailCard
      node={selectedNode}
      response={neighborhood}
      edgeCount={
        neighborhood.edges.filter(
          (e) => e.source === selectedNode.id || e.target === selectedNode.id
        ).length
      }
      onClose={() => setSelectedId(null)}
      onOpenReport={openReport}
      onExplore={(slug) => {
        const targetNode = neighborhood.nodes.find((n) => n.id === slug);
        handleNavigateStrain(
          slug,
          String(targetNode?.data.name ?? targetNode?.label ?? slug)
        );
      }}
      onDataChanged={refreshKb}
    />
  ) : neighborhood ? (
    <SubjectRail
      response={neighborhood}
      strain={activeStrain}
      researching={researching}
      claimCount={claimCount}
      claimSource={claimSource}
      pendingForStrain={pendingForActiveStrain}
      onOpenReport={openReport}
      onReview={() => setPanelOpen(true)}
      onDeepen={handleResearchClick}
      onSelect={handleSelectNode}
      onExploreStrain={(strainName) => handleNavigateStrain(strainName, strainName)}
      onOpenPending={openPendingQueue}
      onDataChanged={refreshKb}
    />
  ) : null;

  return (
  <div className="flex h-screen h-dvh flex-col overflow-hidden">
    {/* ── Header ──────────────────────────────────────────── */}
    <header className="flex shrink-0 items-center gap-2 border-b border-[var(--border)] bg-[var(--bg-deep)]/90 px-3 py-2 sm:gap-4 sm:px-6 sm:py-2.5">
      <div className="flex shrink-0 items-center gap-2 sm:gap-3">
        <div className="flex h-8 w-8 items-center justify-center rounded-lg border border-[var(--border)] bg-[var(--bg-surface)] text-base font-medium text-[var(--accent)]">
          S
        </div>
        <div className="hidden min-[400px]:block">
          <div className="text-[15px] font-medium tracking-tight text-[var(--text-primary)]">
            CRS-01
          </div>
          <div className="hidden text-[9.5px] uppercase tracking-[0.06em] text-[var(--text-muted)] sm:block">
            Cannabis Research Sentinel
          </div>
        </div>
      </div>

      <div className="flex min-w-0 flex-1 items-center justify-end gap-2">
        <div className="min-w-0 flex-1 sm:max-w-[300px]">
          <SearchAutocomplete
            value={searchValue}
            onChange={setSearchValue}
            onSubmit={handleSearchSubmit}
            onSelectMatch={handleAutocompleteSelect}
            placeholder="Search strain or alias…"
          />
        </div>
        {healthStatus && (
          <div className="hidden items-center gap-2 rounded-full border border-[var(--border)] bg-[var(--bg-surface)]/60 px-3 py-1.5 text-[10.5px] text-[var(--text-muted)] sm:flex">
            <span
              className="h-1.5 w-1.5 rounded-full"
              style={{
                background:
                  healthStatus.status === "error"
                    ? "var(--trust-anecdotal)"
                    : "var(--trust-community)",
              }}
            />
            {healthStatus.status === "error" ? "KB offline" : "KB online"} ·
            v{healthStatus.version}
          </div>
        )}
        <div className="relative shrink-0">
          <button
            type="button"
            onClick={checkHealth}
            title="System status & KB overview"
            aria-expanded={healthOpen}
            className="flex cursor-pointer items-center rounded-lg border border-[var(--border)] bg-transparent px-3 py-2 text-xs text-[var(--text-muted)] hover:border-[var(--accent)] hover:bg-[var(--bg-surface)] hover:text-[var(--text-primary)]"
          >
            ⚙
          </button>
          {healthOpen && (
            <div
              role="dialog"
              aria-label="System health and knowledge base status"
              className="absolute right-0 top-full z-50 mt-2 w-[290px] max-w-[calc(100vw-1.5rem)] rounded-xl border border-[var(--border)] bg-[#0F2A1F] p-3.5 text-xs shadow-2xl"
            >
              <div className="mb-2 flex items-center justify-between">
                <span className="text-[9.5px] uppercase tracking-[0.16em] text-[var(--accent)]">
                  System status
                </span>
                <button
                  type="button"
                  onClick={() => setHealthOpen(false)}
                  aria-label="Close system status"
                  className="cursor-pointer rounded px-1.5 py-0.5 text-[11px] text-[var(--text-muted)] hover:text-[var(--text-primary)]"
                >
                  ✕
                </button>
              </div>
              <div className="mb-2.5 flex items-center gap-2 text-[11.5px] text-[var(--text-primary)]">
                <span
                  className="h-2 w-2 rounded-full"
                  style={{
                    background:
                      healthStatus?.status === "error"
                        ? "var(--trust-contradicted)"
                        : "var(--trust-community)",
                  }}
                />
                {healthStatus?.status === "error" ? "Backend unreachable" : "KB online"}
                {healthStatus?.version ? ` · v${healthStatus.version}` : ""}
              </div>
              {graphStats && (
                <>
                  <div className="mb-2.5 grid grid-cols-2 gap-1.5 text-[10.5px] text-[var(--text-muted)]">
                    <div className="rounded border border-[var(--border)] bg-[var(--bg-surface)]/40 px-2 py-1">
                      <span className="font-mono text-[var(--text-primary)]">
                        {graphStats.nodeTypes?.Strain ?? 0}
                      </span>{" "}
                      strains
                    </div>
                    <div className="rounded border border-[var(--border)] bg-[var(--bg-surface)]/40 px-2 py-1">
                      <span className="font-mono text-[var(--text-primary)]">
                        {graphStats.totalEdges}
                      </span>{" "}
                      edges
                    </div>
                    <div className="rounded border border-[var(--border)] bg-[var(--bg-surface)]/40 px-2 py-1">
                      <span className="font-mono text-[var(--text-primary)]">
                        {graphStats.totalSources}
                      </span>{" "}
                      sources
                    </div>
                    <div className="rounded border border-[var(--border)] bg-[var(--bg-surface)]/40 px-2 py-1">
                      <span className="font-mono text-[var(--text-primary)]">
                        {graphStats.pendingParentObservations}
                      </span>{" "}
                      pending obs
                    </div>
                    <div className="rounded border border-[var(--border)] bg-[var(--bg-surface)]/40 px-2 py-1">
                      <span className="font-mono text-[var(--text-primary)]">
                        {graphStats.researchRuns}
                      </span>{" "}
                      runs
                    </div>
                    <div className="rounded border border-[var(--border)] bg-[var(--bg-surface)]/40 px-2 py-1">
                      <span className="font-mono text-[var(--text-primary)]">
                        {graphStats.llmSpend?.calls ?? 0}
                      </span>{" "}
                      LLM calls
                    </div>
                  </div>
                  {graphStats.runtime && (
                    <div className="mb-3 rounded-lg border border-[var(--border)] bg-[var(--bg-surface)]/30 p-2.5 text-[10px]">
                      <div className="mb-1.5 flex items-center justify-between">
                        <span className="uppercase tracking-[0.14em] text-[var(--text-faint)]">
                          Research pipeline
                        </span>
                        <span
                          className="rounded-full border px-1.5 py-0.5 text-[8.5px] font-semibold uppercase tracking-[0.1em]"
                          style={{
                            color:
                              graphStats.runtime.llm.status === "error"
                                ? "var(--trust-contradicted)"
                                : graphStats.runtime.llm.status === "ok"
                                ? "var(--trust-community)"
                                : "var(--trust-anecdotal)",
                            borderColor:
                              graphStats.runtime.llm.status === "error"
                                ? "var(--trust-contradicted)"
                                : graphStats.runtime.llm.status === "ok"
                                ? "var(--trust-community)"
                                : "var(--border)",
                          }}
                        >
                          LLM{" "}
                          {graphStats.runtime.llm.status === "error"
                            ? "degraded"
                            : graphStats.runtime.llm.status === "ok"
                            ? "ready"
                            : "off"}
                        </span>
                      </div>
                      <div className="space-y-1 text-[var(--text-muted)]">
                        <div>
                          Search:{" "}
                          <span className="text-[var(--text-primary)]">
                            {graphStats.runtime.providers.join(" + ") || "none"}
                          </span>
                          {graphStats.runtime.searxngConfigured && (
                            <span className="text-[var(--text-faint)]">
                              {" "}
                              ({graphStats.runtime.searxngEngines})
                            </span>
                          )}
                        </div>
                        <div>
                          Extractor:{" "}
                          <span className="text-[var(--text-primary)]">
                            {graphStats.runtime.llm.configured
                              ? graphStats.runtime.llm.model
                              : "regex only"}
                          </span>
                        </div>
                      </div>
                      {graphStats.runtime.llm.lastError && (
                        <div
                          className="mt-2 rounded border px-2 py-1.5 text-[9.5px] leading-snug"
                          style={{
                            borderColor: "var(--trust-contradicted)",
                            color: "var(--text-primary)",
                            background: "rgba(239,68,68,0.12)",
                          }}
                        >
                          {graphStats.runtime.llm.lastError}
                        </div>
                      )}
                    </div>
                  )}
                </>
              )}
              <button
                type="button"
                onClick={() => {
                  fetchHealth().then(setHealthStatus).catch(() => {});
                  fetchGraphStats().then(setGraphStats).catch(() => {});
                }}
                className="w-full cursor-pointer rounded-md border border-[var(--border)] py-1.5 text-[10px] uppercase tracking-[0.12em] text-[var(--text-muted)] hover:border-[var(--accent)] hover:text-[var(--text-primary)]"
              >
                Refresh status
              </button>
            </div>
          )}
        </div>
      </div>
    </header>

    {/* ── Toolbar: views + methodology + strain shortcuts ─── */}
    <div className="flex shrink-0 items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--bg-deep)]/60 px-3 py-2 sm:gap-4 sm:px-4">
      {/* The "?" and Stats sit beside (not inside) the tablist so the
          ViewSwitcher's role="tablist" stays intact. */}
      <div className="flex min-w-0 flex-1 items-center gap-2">
        <div className="min-w-0 overflow-x-auto">
          <ViewSwitcher view={view} onChange={setView} reportBadge={claimCount} />
        </div>
        <button
          type="button"
          onClick={() => setMethodologyOpen(true)}
          aria-label="Open methodology — how CRS-01 decides what to show"
          title="Methodology"
          className="flex h-8 w-8 shrink-0 cursor-pointer items-center justify-center rounded-full border border-[var(--border)] bg-transparent text-[13px] text-[var(--text-muted)] transition-colors hover:border-[var(--accent)] hover:text-[var(--text-primary)]"
        >
          ?
        </button>
        <button
          type="button"
          onClick={() => openPendingQueue()}
          title="Review candidate parents held by the unresolved-parent gate"
          className="flex h-8 shrink-0 cursor-pointer items-center gap-1.5 rounded-full border border-[var(--border)] bg-transparent px-3 text-[10px] uppercase tracking-[0.1em] text-[var(--text-muted)] transition-colors hover:border-[var(--accent)] hover:text-[var(--text-primary)]"
        >
          {(pendingData?.totalParents ?? 0) > 0 && (
            <span className="h-1.5 w-1.5 rounded-full bg-[var(--accent)]" aria-hidden />
          )}
          <span>Pending</span>
          <span className="font-mono tabular-nums text-[var(--text-primary)]">
            {pendingData?.totalParents ?? 0}
          </span>
        </button>
      </div>
      <div className="flex items-center gap-4">
        {researching && (
          <span className="hidden items-center gap-2 rounded-full border border-[var(--border)] px-3 py-1 text-[10px] uppercase tracking-[0.1em] text-[var(--text-muted)] md:flex">
            <span className="h-2 w-2 animate-pulse rounded-full bg-[var(--accent)]" />
            Researching
          </span>
        )}
        {suggestions && suggestions.length > 0 && (
          <div className="hidden lg:block">
            <SuggestionChips
              suggestions={suggestions}
              onSelect={handleSuggestion}
              activeSlug={neighborhood?.slug ?? activeStrain}
            />
          </div>
        )}
      </div>
    </div>
    {suggestions && suggestions.length > 0 && (
      <div className="flex shrink-0 items-center overflow-x-auto border-b border-[var(--border)] bg-[var(--bg-deep)]/40 px-3 py-1.5 lg:hidden">
        <SuggestionChips
          suggestions={suggestions}
          onSelect={handleSuggestion}
          activeSlug={neighborhood?.slug ?? activeStrain}
        />
      </div>
    )}

    {/* ── Workspace ────────────────────────────────────────── */}
    <main className="min-h-0 flex-1 overflow-hidden">
      {view === "graph" && (
        <>
        <div className="flex h-full flex-col md:flex-row">
          {/* ── Graph pane (~70%) ─────────────────────────── */}
          <section className="relative min-h-0 min-w-0 flex-1">
            {neighborhoodLoading && !neighborhood && !researching && !neighborhoodOutage && (
              <CanvasSkeleton strain={activeStrain} />
            )}

            {researching && !neighborhood && !neighborhoodOutage && (
              <PaneNotice
                title={`Searching the open web for ${activeStrain}…`}
                subtitle="A claim is kept only when a source states it. They appear here as they're found."
              />
            )}

            {/* Outage — the backend answered with an error, or not at all.
                Never rendered as a missing strain, and never replaced by
                "Pick a strain in the Graph view". */}
            {neighborhoodOutage && !neighborhood && (
              <ServiceUnavailableState
                message={neighborhoodOutage}
                onRetry={handleRetry}
              />
            )}

            {/* Research failure after a 404 — surface the error + retry honestly. */}
            {researchError && !neighborhoodOutage && !neighborhood && !researching && (
              <ServiceUnavailableState
                message={researchError}
                onRetry={handleResearchClick}
              />
            )}

            {/* Genuine 404 or 0-claim live research with no neighborhood graph yet. */}
            {neighborhoodError &&
              !neighborhoodOutage &&
              !researchError &&
              !neighborhood &&
              !researching &&
              (!researchClaims || researchClaims.length === 0) && (
              <EmptyState
                strain={activeStrain}
                onRetry={handleRetry}
                onResearch={handleResearchClick}
                suggestions={notFoundSuggestions}
                onSuggestion={handleNotfoundSuggestion}
              />
            )}

            {neighborhood && (
              <GraphCanvas
                response={neighborhood}
                selectedId={selectedId}
                onSelect={handleSelectNode}
                status={neighborhoodLoading && neighborhood ? "Refreshing…" : null}
              />
            )}
          </section>

          {showRailPeek && (
            <RailPeek
              name={peekName}
              tier={peekTier}
              researching={researching}
              onOpen={() => setRailSheetOpen(true)}
            />
          )}

          {mountDesktopRail && (
            <aside className="hidden h-full w-[340px] shrink-0 flex-col border-l border-[var(--border)] bg-[#12241B] md:flex xl:w-[400px]">
              {railBody}
            </aside>
          )}
        </div>
        {mountMobileSheet && railBody && (
          <MobileRailSheet onClose={() => setRailSheetOpen(false)}>
            {railBody}
          </MobileRailSheet>
        )}
        </>
      )}

      {view === "report" &&
        (neighborhood ? (
          <ReportView
            response={neighborhood}
            pendingForStrain={pendingForActiveStrain}
            onBack={() => setView("graph")}
            onExploreStrain={(strainName) => {
              setView("graph");
              handleNavigateStrain(strainName, strainName);
            }}
            onOpenPending={openPendingQueue}
            onDataChanged={refreshKb}
          />
        ) : neighborhoodOutage ? (
          <ServiceUnavailableState
            message={neighborhoodOutage}
            onRetry={handleRetry}
          />
        ) : researchError ? (
          <ServiceUnavailableState
            message={researchError}
            onRetry={handleResearchClick}
          />
        ) : (
          <NoStrainState
            what="research dossier"
            strain={activeStrain}
            loading={neighborhoodLoading || researching}
            onGoToGraph={() => setView("graph")}
          />
        ))}
    </main>

    <MethodologyDrawer
      open={methodologyOpen}
      onClose={() => setMethodologyOpen(false)}
    />
    <PendingParentsDrawer
      open={pendingDrawerOpen}
      initialChildFilter={pendingChildFilter}
      onClose={() => setPendingDrawerOpen(false)}
      onResolved={refreshKb}
      onNavigateStrain={(strainTarget) => {
        setPendingDrawerOpen(false);
        setView("graph");
        handleNavigateStrain(strainTarget, strainTarget);
      }}
    />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Phone rail — the desktop column is hidden below md. A peek keeps the
// strain name and tier on screen; Details opens the same rail body.
// ---------------------------------------------------------------------------

function useIsNarrow() {
  const [narrow, setNarrow] = useState<boolean | null>(null);
  useEffect(() => {
    const mq = window.matchMedia("(max-width: 767px)");
    const apply = () => setNarrow(mq.matches);
    apply();
    mq.addEventListener("change", apply);
    return () => mq.removeEventListener("change", apply);
  }, []);
  return narrow;
}

function RailPeek({
  name,
  tier,
  researching,
  onOpen,
}: {
  name: string;
  tier?: TrustTier;
  researching: boolean;
  onOpen: () => void;
}) {
  const color = tier ? getTrustTierColor(tier) : "var(--accent)";
  return (
    <button
      type="button"
      onClick={onOpen}
      className="flex w-full shrink-0 items-center justify-between gap-3 border-t border-[var(--border)] bg-[#12241B] px-4 py-3 text-left md:hidden"
    >
      <span className="min-w-0">
        <span className="mb-0.5 flex items-center gap-2">
          {tier && (
            <span
              className="rounded border px-1.5 py-0.5 text-[8px] uppercase tracking-[0.06em]"
              style={{ color, borderColor: `${color}60` }}
            >
              {getTrustTierLabel(tier)}
            </span>
          )}
          {researching && (
            <span className="text-[9px] uppercase tracking-[0.12em] text-[var(--text-muted)]">
              Researching
            </span>
          )}
        </span>
        <span className="block truncate font-serif text-[18px] italic leading-tight text-[var(--text-primary)]">
          {name}
        </span>
      </span>
      <span className="shrink-0 text-[10px] uppercase tracking-[0.12em] text-[var(--accent)]">
        Details
      </span>
    </button>
  );
}

function MobileRailSheet({
  onClose,
  children,
}: {
  onClose: () => void;
  children: ReactNode;
}) {
  const sheetRef = useRef<HTMLElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);
  // The element focus should return to when the sheet closes.
  const previousFocusRef = useRef<HTMLElement | null>(null);
  // Latest onClose without re-running the mount/unmount effect (the parent
  // passes an inline arrow whose identity changes every render).
  const onCloseRef = useRef(onClose);

  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    // Remember where focus came from, then move it into the dialog.
    previousFocusRef.current =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    closeButtonRef.current?.focus();

    const focusable = (root: HTMLElement) =>
      Array.from(
        root.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'
        )
      ).filter((el) => el.getClientRects().length > 0);

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onCloseRef.current();
        return;
      }
      if (e.key !== "Tab") return;

      const root = sheetRef.current;
      if (!root) return;
      const items = focusable(root);
      if (items.length === 0) {
        e.preventDefault();
        root.focus();
        return;
      }

      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement as HTMLElement | null;
      const inside = active !== null && root.contains(active);

      if (e.shiftKey) {
        if (!inside || active === first) {
          e.preventDefault();
          last.focus();
        }
      } else if (!inside || active === last) {
        e.preventDefault();
        first.focus();
      }
    };

    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      // Restore focus only if the previously focused node is still mounted.
      const previous = previousFocusRef.current;
      if (previous && previous.isConnected) previous.focus();
    };
  }, []);

  return (
    <div className="md:hidden">
      <button
        type="button"
        aria-label="Close strain details"
        className="fixed inset-0 z-40 bg-black/50"
        onClick={onClose}
      />
      <aside
        ref={sheetRef}
        role="dialog"
        aria-modal="true"
        aria-label="Strain details"
        tabIndex={-1}
        className="fixed inset-x-0 bottom-0 z-40 flex h-[min(85vh,720px)] flex-col overflow-hidden rounded-t-2xl border-t border-[var(--border)] bg-[#12241B] shadow-[0_-16px_48px_rgba(0,0,0,0.5)] outline-none"
      >
        <div className="flex shrink-0 items-center justify-between gap-3 border-b border-[var(--border)] px-4 py-2.5">
          <span className="text-[10px] uppercase tracking-[0.16em] text-[var(--text-faint)]">
            Strain details
          </span>
          <button
            ref={closeButtonRef}
            type="button"
            onClick={onClose}
            className="rounded-md border border-[var(--border)] px-2.5 py-1 text-[11px] uppercase tracking-[0.08em] text-[var(--text-muted)] hover:text-[var(--text-primary)]"
          >
            Close
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto">{children}</div>
      </aside>
    </div>
  );
}

// ---------------------------------------------------------------------------
// No-strain empty state for the gated views (Report / Sources). Honest:
// nothing is rendered as if it were data. Loading reuses the researching
// placeholder; once settled without a neighborhood we say exactly that.
// ---------------------------------------------------------------------------

function NoStrainState({
  what,
  strain,
  loading,
  onGoToGraph,
}: {
  what: string;
  strain: string;
  loading: boolean;
  onGoToGraph: () => void;
}) {
  if (loading) {
    return (
      <PaneNotice
        title={`Loading ${strain}…`}
        subtitle={`The ${what} opens as soon as its neighborhood is on file.`}
      />
    );
  }
  return (
    <div
      className="flex h-full w-full flex-col items-center justify-center gap-5 px-8 text-center"
      style={{ background: "var(--bg-deep)" }}
    >
      <svg
        width="88"
        height="88"
        viewBox="0 0 96 96"
        fill="none"
        className="text-[var(--text-faint)]"
        aria-hidden
      >
        <circle
          cx="48" cy="48" r="40"
          stroke="currentColor" strokeOpacity="0.25" strokeDasharray="2 4"
        />
        <circle cx="48" cy="48" r="6" fill="currentColor" opacity="0.4" />
      </svg>
      <div className="max-w-md">
        <div className="mb-2 text-[10px] uppercase tracking-[0.16em] text-[var(--text-faint)]">
          No strain loaded
        </div>
        <h2 className="text-[18px] font-medium leading-relaxed text-[var(--text-primary)]">
          Pick a strain in the Graph view to see its{" "}
          <span className="italic" style={{ color: "var(--accent)" }}>
            {what}
          </span>
          .
        </h2>
      </div>
      <button
        type="button"
        onClick={onGoToGraph}
        className="rounded-lg border border-[var(--accent)] bg-[var(--accent)]/10 px-3.5 py-1.5 text-[11px] uppercase tracking-[0.08em] text-[var(--accent)] transition-colors hover:bg-[var(--accent)]/20"
      >
        Open the Graph view →
      </button>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Backend outage — honest about WHY nothing is shown. Distinct from the
// 404/EmptyState path and from NoStrainState: a 5xx or an unreachable
// backend must never be dressed up as a missing strain or a missing pick.
// ---------------------------------------------------------------------------

function ServiceUnavailableState({
  message,
  onRetry,
}: {
  message: string;
  onRetry: () => void;
}) {
  return (
    <div
      role="alert"
      className="flex h-full w-full flex-col items-center justify-center gap-5 px-8 text-center"
      style={{ background: "var(--bg-deep)" }}
    >
      <div
        aria-hidden
        className="flex h-12 w-12 items-center justify-center rounded-full border text-[22px]"
        style={{
          color: "var(--trust-anecdotal)",
          borderColor: "var(--border)",
        }}
      >
        ⚠
      </div>
      <div className="max-w-md">
        <div className="mb-2 text-[10px] uppercase tracking-[0.16em] text-[var(--text-faint)]">
          Service unavailable
        </div>
        <h2 className="text-[18px] font-medium leading-relaxed text-[var(--text-primary)]">
          The CRS-01 backend could not be reached.
        </h2>
        <p className="mt-2 break-words text-[12px] leading-relaxed text-[var(--text-muted)]">
          {message}
        </p>
        <p className="mt-2 text-[11.5px] leading-relaxed text-[var(--text-faint)]">
          This is a connection problem, not a missing strain — nothing is being
          invented to fill the gap.
        </p>
      </div>
      <button
        type="button"
        onClick={onRetry}
        className="rounded-lg border border-[var(--accent)] bg-[var(--accent)]/10 px-3.5 py-1.5 text-[11px] uppercase tracking-[0.08em] text-[var(--accent)] transition-colors hover:bg-[var(--accent)]/20"
      >
        Retry
      </button>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Loading skeleton + researching placeholder
// ---------------------------------------------------------------------------

function CanvasSkeleton({ strain }: { strain: string }) {
  return (
    <div
      className="flex h-full w-full items-center justify-center"
      style={{ background: "var(--bg-deep)" }}
    >
      <div className="flex flex-col items-center gap-3">
        <div className="h-8 w-8 animate-spin rounded-full border-2 border-[var(--border)] border-t-[var(--accent)]" />
        <div className="text-[11px] uppercase tracking-[0.12em] text-[var(--text-muted)]">
          Loading {strain}…
        </div>
      </div>
    </div>
  );
}

function PaneNotice({ title, subtitle }: { title: string; subtitle: string }) {
  return (
    <div className="flex h-full w-full items-center justify-center px-8" style={{ background: "var(--bg-deep)" }}>
      <div className="flex max-w-md flex-col items-center gap-3 text-center">
        <div className="h-8 w-8 animate-spin rounded-full border-2 border-[var(--border)] border-t-[var(--accent)]" />
        <div className="text-[14px] font-medium text-[var(--text-primary)]">{title}</div>
        <div className="text-[11.5px] leading-relaxed text-[var(--text-muted)]">{subtitle}</div>
      </div>
    </div>
  );
}
