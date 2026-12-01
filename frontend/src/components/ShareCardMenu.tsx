"use client";

import { useCallback, useEffect, useId, useRef, useState } from "react";

import { getTrustTierLabel, type TrustTier } from "@/lib/types";

// =============================================================================
// ShareCardMenu — a compact, theme-aware share affordance for a loaded strain.
//
// Offers the copy-link / download-card / copy-citation actions without ever
// inventing content: the citation reads only what the caller observed (tier,
// parentage, source count, canonical URL), and absent pieces say so plainly.
//
// Accessibility: a disclosure pattern — the trigger keeps aria-expanded and
// owns the panel. Opening moves focus to the first action, Escape closes and
// returns focus to the trigger, and any click outside the menu closes it.
// =============================================================================

type ShareTheme = "dark" | "paper";

// Local palette (dark rail + editorial paper). Deliberately NOT the trust-tier
// token hexes — tier color is only read through `@/lib/types`.
const PALETTE: Record<
  ShareTheme,
  {
    trigger: string;
    triggerBorder: string;
    triggerHover: string;
    panel: string;
    panelBorder: string;
    item: string;
    itemHover: string;
    itemHoverBg: string;
    muted: string;
    divider: string;
    fieldBg: string;
  }
> = {
  dark: {
    trigger: "#8B9A8E",
    triggerBorder: "#2A4A3A",
    triggerHover: "#EDE6D8",
    panel: "#1F3A2F",
    panelBorder: "#2A4A3A",
    item: "#EDE6D8",
    itemHover: "#EDE6D8",
    itemHoverBg: "#2A4A3A",
    muted: "#8B9A8E",
    divider: "#2A4A3A",
    fieldBg: "#0F2A1F",
  },
  paper: {
    trigger: "#5A6B5F",
    triggerBorder: "#C8C0AC",
    triggerHover: "#1F2A22",
    panel: "#FBF8F0",
    panelBorder: "#C8C0AC",
    item: "#2A3A2E",
    itemHover: "#1F2A22",
    itemHoverBg: "#F6F2E8",
    muted: "#8B9A8E",
    divider: "#C8C0AC",
    fieldBg: "#FFFFFF",
  },
};

/** Clipboard write with a legacy fallback; false means the copy genuinely
 * failed, so the UI never claims "Copied" when it did not. */
async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to the legacy path
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}

export default function ShareCardMenu({
  slug,
  name,
  tier,
  parentsText,
  sourcesCount,
  hasConflicts = false,
  theme = "dark",
  className = "",
}: {
  slug: string;
  name: string;
  tier?: TrustTier | null;
  /** Observed parent lineage ("A × B"), or undefined when none is on file. */
  parentsText?: string;
  sourcesCount?: number | null;
  /**
   * The sources do NOT agree on a parent set (CONTRADICTED verdict, or a
   * disagreeing lineage edge). A combined "A × B × C" would be a cross no
   * source ever asserted, so the citation names the dispute instead.
   */
  hasConflicts?: boolean;
  theme?: ShareTheme;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState<"link" | "cite" | null>(null);
  const [copyFailed, setCopyFailed] = useState<{ which: "link" | "cite"; text: string } | null>(
    null
  );
  const rootRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const firstItemRef = useRef<HTMLButtonElement | null>(null);
  const timerRef = useRef<number | null>(null);
  const menuId = useId();
  const c = PALETTE[theme];

  const close = useCallback((refocus: boolean) => {
    setOpen(false);
    if (refocus) triggerRef.current?.focus();
  }, []);

  // Outside click + Escape. Listeners are only attached while open, so a
  // closed menu costs nothing.
  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: MouseEvent | PointerEvent) => {
      const root = rootRef.current;
      if (root && !root.contains(e.target as Node)) close(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      // Capture phase + stop everything: this popover closes, and the same
      // Escape must not also reach (and dismiss) an enclosing container such
      // as MobileRailSheet.
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      close(true);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown, true);
    };
  }, [open, close]);

  // Move focus into the menu when it opens; clear the copied timer on unmount.
  useEffect(() => {
    if (open) firstItemRef.current?.focus();
  }, [open]);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    };
  }, []);

  const flashCopied = useCallback((which: "link" | "cite") => {
    setCopied(which);
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setCopied(null), 1600);
  }, []);

  if (!slug) return null;

  const ogHref = `/api/og?strain=${encodeURIComponent(slug)}`;
  const squareHref = `${ogHref}&format=square`;

  const tierLabel = tier ? getTrustTierLabel(tier) : "unrated";
  // A disputed parentage is never collapsed into one cross. Say so plainly.
  const parents = hasConflicts
    ? "Conflicting lineage reports on file — inspect sources"
    : (parentsText || "").trim() || "no documented parentage";
  const sources =
    typeof sourcesCount === "number" && sourcesCount > 0
      ? `${sourcesCount} source${sourcesCount === 1 ? "" : "s"}`
      : "sources not recorded";

  // Built only inside a browser handler — `window` is absent during the
  // server render of this client component, so it must never run at render.
  const buildShareUrl = () => `${window.location.origin}/?strain=${encodeURIComponent(slug)}`;

  /** Copy `text`; on total failure surface it for manual copying instead of
   * silently doing nothing. */
  const runCopy = async (which: "link" | "cite", text: string) => {
    const ok = await copyText(text);
    if (ok) {
      setCopyFailed(null);
      flashCopied(which);
    } else {
      setCopied(null);
      setCopyFailed({ which, text });
    }
  };

  // Copy actions intentionally keep the menu open so the "Copied ✓"
  // feedback is actually visible; outside-click or Escape dismisses it.
  const handleCopyLink = () => runCopy("link", buildShareUrl());

  const handleCopyCitation = () => {
    const parentage = hasConflicts
      ? "Parentage disputed across sources — inspect sources"
      : parents;
    runCopy(
      "cite",
      `**${name}** (${tierLabel}) — ${parentage} · ${sources} · ${buildShareUrl()}`
    );
  };

  const itemBase =
    "flex w-full cursor-pointer items-center justify-between gap-3 rounded-lg px-3 py-2 text-left text-[11.5px] leading-snug transition-colors";
  const itemStyle = { color: c.item } as const;

  return (
    <div ref={rootRef} className={`relative inline-block ${className}`}>
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="true"
        aria-controls={menuId}
        aria-label={`Share ${name}`}
        className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[10px] uppercase tracking-[0.12em] transition-colors"
        style={{
          borderColor: c.triggerBorder,
          color: open ? c.triggerHover : c.trigger,
          background: "transparent",
        }}
      >
        <span aria-hidden>↗</span>
        Share
      </button>

      {open && (
        <div
          id={menuId}
          role="group"
          aria-label="Share options"
          className="absolute right-0 top-full z-30 mt-1.5 w-[248px] rounded-xl border p-1.5 shadow-xl"
          style={{ background: c.panel, borderColor: c.panelBorder }}
        >
          <button
            ref={firstItemRef}
            type="button"
            onClick={handleCopyLink}
            className={itemBase}
            style={itemStyle}
            onMouseEnter={(e) => (e.currentTarget.style.background = c.itemHoverBg)}
            onMouseLeave={(e) => (e.currentTarget.style.background = "transparent")}
          >
            <span>Copy link</span>
            <span className="text-[10px]" style={{ color: copied === "link" ? c.item : c.muted }}>
              {copied === "link" ? "Copied ✓" : ""}
            </span>
          </button>

          <a
            href={ogHref}
            download={`${slug}-crs01-card.png`}
            onClick={() => close(false)}
            className={itemBase}
            style={itemStyle}
            onMouseEnter={(e) => (e.currentTarget.style.background = c.itemHoverBg)}
            onMouseLeave={(e) => (e.currentTarget.style.background = "transparent")}
          >
            <span>Download Discord / X card</span>
            <span className="text-[10px]" style={{ color: c.muted }}>
              1200×630
            </span>
          </a>

          <a
            href={squareHref}
            download={`${slug}-crs01-square.png`}
            onClick={() => close(false)}
            className={itemBase}
            style={itemStyle}
            onMouseEnter={(e) => (e.currentTarget.style.background = c.itemHoverBg)}
            onMouseLeave={(e) => (e.currentTarget.style.background = "transparent")}
          >
            <span>Download IG / square card</span>
            <span className="text-[10px]" style={{ color: c.muted }}>
              1080×1080
            </span>
          </a>

          <div
            className="my-1 border-t"
            style={{ borderColor: c.divider }}
            role="separator"
            aria-hidden
          />

          <button
            type="button"
            onClick={handleCopyCitation}
            className={itemBase}
            style={itemStyle}
            onMouseEnter={(e) => (e.currentTarget.style.background = c.itemHoverBg)}
            onMouseLeave={(e) => (e.currentTarget.style.background = "transparent")}
          >
            <span>Copy forum citation</span>
            <span className="text-[10px]" style={{ color: copied === "cite" ? c.item : c.muted }}>
              {copied === "cite" ? "Copied ✓" : "Markdown"}
            </span>
          </button>

          {copyFailed && (
            <div
              className="mt-1 border-t px-3 pb-2 pt-2"
              style={{ borderColor: c.divider }}
            >
              <div className="text-[10px] leading-snug" style={{ color: c.muted }}>
                {/* Clipboard blocked — never fail silently: hand over the text. */}
                Couldn&apos;t copy automatically. Select and copy it manually:
              </div>
              <input
                readOnly
                value={copyFailed.text}
                aria-label="Text to copy manually"
                spellCheck={false}
                onClick={(e) => e.currentTarget.select()}
                onFocus={(e) => e.currentTarget.select()}
                className="mt-1 w-full rounded-md border px-2 py-1 text-[10.5px]"
                style={{
                  background: c.fieldBg,
                  borderColor: c.panelBorder,
                  color: c.item,
                }}
              />
            </div>
          )}
        </div>
      )}
    </div>
  );
}
