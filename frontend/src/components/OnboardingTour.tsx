"use client";

import { useCallback, useEffect, type ReactNode } from "react";

import { TRUST_TIER_META, getTrustTierColor, type TrustTier } from "@/lib/types";

// =============================================================================
// OnboardingTour — a compact, NON-BLOCKING first-run card for CRS-01.
//
// It never veils or locks the page: Graph / Report / Sources / Search stay
// usable underneath, there is no focus trap, and nothing here touches trust
// tiers. It teaches only what the code actually does, and it can always be
// dismissed with Skip, ×, Escape, or the final Done.
//
// Dark mode only; display hexes come from the local page palette, and every
// tier color is read through `@/lib/types` — never hardcoded here.
// =============================================================================

export const TOUR_STORAGE_KEY = "crs01_tour_seen_v1";

// Read/write fallback for browsers where storage is unavailable (SSR, private
// browsing, blocked cookies) — and for a browser whose storage throws only on
// write. Without it, a failed write would re-open the tour on every render.
const memory = { seen: false };

/**
 * Whether the tour has already been completed or dismissed. Fails closed to
 * this session's in-memory flag, so a broken `localStorage` can never make
 * the card reappear endlessly. Never throws.
 */
export function hasSeenTour(): boolean {
  if (memory.seen) return true;
  if (typeof window === "undefined") return false;
  try {
    return window.localStorage.getItem(TOUR_STORAGE_KEY) === "1";
  } catch {
    return memory.seen;
  }
}

/** Remember that the tour was seen. The in-memory flag is always set first, so
 * dismissal sticks for this session even if persistence fails. Never throws. */
export function markTourSeen(): void {
  memory.seen = true;
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(TOUR_STORAGE_KEY, "1");
  } catch {
    // Storage blocked or full — the session flag already covers us.
  }
}

// Local page palette. None of these are trust-tier tokens.
const CARD_BG = "#0F2A1F";
const CARD_BORDER = "#2A4A3A";
const TEXT_PRIMARY = "#EDE6D8";
const TEXT_MUTED = "#8B9A8E";
const GOLD_DIM = "#8B6914";
const SANS = "var(--font-inter), Inter, sans-serif";

// The four tiers, in the order the methodology drawer presents them. Labels
// and colors come from TRUST_TIER_META; the one-line rules state the LOCKED
// model from AGENTS.md/SPEC.md §3 (2+ independent domains ⇒ community
// consensus; VERIFIED is human-only; CONTRADICTED sets are kept on file).
const TIER_RULES: Array<{ tier: TrustTier; rule: string }> = [
  {
    tier: "VERIFIED",
    rule: "Assigned by human curators only — never by the pipeline.",
  },
  {
    tier: "COMMUNITY_CONSENSUS",
    rule: "Two or more independent domains agree.",
  },
  {
    tier: "ANECDOTAL",
    rule: "A single source. Shown with a caveat.",
  },
  {
    tier: "CONTRADICTED",
    rule: "Conflicting parent sets — kept on file, hidden by default.",
  },
];

interface Step {
  title: string;
  body: ReactNode;
}

const STEPS: Step[] = [
  {
    title: "What CRS-01 is",
    body: (
      <>
        A graph-first record of cannabis breeding lineage, assembled from open-web,
        forum, and archive evidence. Every connection is traceable to a public source —{" "}
        <em>“A missing connection is more honest than a false one.”</em>
      </>
    ),
  },
  {
    title: "Explore Graph, Report & Sources",
    body: (
      <>
        Click any node on the wheel to see its provenance. Open the full editorial{" "}
        <strong>Report</strong>, or filter the raw citations in <strong>Sources</strong> —
        Forums &amp; Archives, Lineage DB, and Signal Grade rankings.
      </>
    ),
  },
  {
    title: "How trust tiers work",
    body: (
      <ul className="flex flex-col gap-1.5">
        {TIER_RULES.map(({ tier, rule }) => (
          <li key={tier} className="flex items-start gap-2">
            <span
              aria-hidden
              className="mt-[5px] inline-block h-2.5 w-2.5 shrink-0 rounded-sm border"
              style={{
                background: getTrustTierColor(tier),
                borderColor: `${getTrustTierColor(tier)}88`,
              }}
            />
            <span>
              <span
                className="font-medium uppercase tracking-[0.04em]"
                style={{ color: TEXT_PRIMARY, fontSize: 10.5 }}
              >
                {TRUST_TIER_META[tier].label}
              </span>{" "}
              — {rule}
            </span>
          </li>
        ))}
      </ul>
    ),
  },
  {
    title: "Research & Share",
    body: (
      <>
        Search any strain — unknown cultivars trigger live web, forum, and Wayback
        research automatically. Use <strong>Share</strong> to copy a link, a forum
        citation, or a shareable card.
      </>
    ),
  },
];

export default function OnboardingTour({
  step,
  onStepChange,
  onClose,
  offsetForPeek = false,
}: {
  step: number;
  onStepChange: (next: number) => void;
  onClose: () => void;
  offsetForPeek?: boolean;
}) {
  const total = STEPS.length;
  const clampedStep = Math.max(0, Math.min(total - 1, step));
  const isFirst = clampedStep === 0;
  const isLast = clampedStep === total - 1;

  // Dismissal is one path: mark seen, then let the parent unmount us. Every
  // exit (Skip, ×, Escape, Done) goes through here.
  const dismiss = useCallback(() => {
    markTourSeen();
    onClose();
  }, [onClose]);

  // Escape dismisses the non-modal tour only when no higher-priority menu or
  // modal dialog is open and nothing already handled the keypress.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (document.querySelector('[role="dialog"], [role="menu"]')) return;
      e.preventDefault();
      e.stopPropagation();
      dismiss();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [dismiss]);

  const btnBase =
    "cursor-pointer rounded-md border px-2.5 py-1 text-[10px] uppercase tracking-[0.1em] transition-colors";

  return (
    <div
      role="region"
      aria-label="CRS-01 quick tour"
      className={`fixed inset-x-3 z-30 rounded-xl border p-4 shadow-2xl md:inset-x-auto md:bottom-4 md:right-4 md:w-[360px] md:max-w-[360px] ${
        offsetForPeek ? "bottom-[84px]" : "bottom-3"
      }`}
      style={{ background: CARD_BG, borderColor: CARD_BORDER, fontFamily: SANS }}
    >
      <div className="mb-2 flex items-center justify-between gap-3">
        <span
          className="text-[9px] uppercase tracking-[0.18em]"
          style={{ color: GOLD_DIM }}
        >
          Quick tour · {clampedStep + 1} of {total}
        </span>
        <button
          type="button"
          onClick={dismiss}
          aria-label="Dismiss quick tour"
          className="cursor-pointer rounded-md border px-1.5 text-[12px] leading-tight"
          style={{ color: TEXT_MUTED, borderColor: CARD_BORDER, background: "transparent" }}
        >
          ×
        </button>
      </div>

      <h2
        className="mb-1.5 text-[14px] font-medium leading-snug"
        style={{ color: TEXT_PRIMARY }}
      >
        {STEPS[clampedStep].title}
      </h2>
      <div className="text-[12px] leading-relaxed" style={{ color: TEXT_MUTED }}>
        {STEPS[clampedStep].body}
      </div>

      <div className="mt-3.5 flex items-center justify-between gap-2">
        <button
          type="button"
          onClick={dismiss}
          className={btnBase}
          style={{ color: TEXT_MUTED, borderColor: "transparent", background: "transparent" }}
        >
          Skip
        </button>

        <div className="flex items-center gap-2">
          {!isFirst && (
            <button
              type="button"
              onClick={() => onStepChange(Math.max(0, clampedStep - 1))}
              className={btnBase}
              style={{ color: TEXT_MUTED, borderColor: CARD_BORDER, background: "transparent" }}
            >
              Back
            </button>
          )}
          <button
            type="button"
            onClick={() =>
              isLast ? dismiss() : onStepChange(Math.min(total - 1, clampedStep + 1))
            }
            className={btnBase}
            style={{ color: TEXT_PRIMARY, borderColor: CARD_BORDER, background: "#1F3A2F" }}
          >
            {isLast ? "Done" : "Next"}
          </button>
        </div>
      </div>
    </div>
  );
}
