import type { Metadata } from "next";

import StrainWorkspace from "@/components/StrainWorkspace";
import { getTrustTierLabel, type TrustTier } from "@/lib/types";

// =============================================================================
// Home — the Server Component shell.
//
// The interactive workspace is a client component (StrainWorkspace); this file
// only owns the per-strain share metadata. Reading `searchParams` opts the
// route into dynamic rendering, so `generateMetadata` never runs at build time
// and the build cannot fail when the backend is down.
// =============================================================================

const API_ORIGIN =
  process.env.INTERNAL_API_URL ||
  process.env.NEXT_PUBLIC_API_URL ||
  "http://127.0.0.1:8000/api/v1";

const METADATA_TIMEOUT_MS = 2000;
const SITE_NAME = "CRS-01 — Cannabis Research Sentinel";
const DEFAULT_DESCRIPTION =
  "Graph-first intelligence layer for cannabis breeding knowledge. Every lineage is traceable to a public source — a missing connection is more honest than a false one.";

interface StrainMetadataPayload {
  data?: {
    name?: string;
    summary?: string | null;
    trust_tier?: string;
    aliases?: string[];
  };
  label?: string;
}

function sanitizeSlug(raw: string | null | undefined): string {
  const slug = String(raw ?? "")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, 120);
  // `.` / `..` / separator-only values survive encodeURIComponent unchanged
  // and can be normalised away as path segments, so they are never a strain.
  if (!slug || /^[.\/\\]+$/.test(slug)) return "";
  return slug;
}

/** Best-effort strain lookup for metadata. Fails open to `null` on any
 * timeout/error/non-200 — the shared card then falls back to the CRS-01
 * defaults rather than asserting metadata that was never observed. */
async function loadStrainMetadata(slug: string): Promise<StrainMetadataPayload | null> {
  try {
    const res = await fetch(`${API_ORIGIN}/graph/strains/${encodeURIComponent(slug)}`, {
      cache: "no-store",
      headers: { Accept: "application/json" },
      signal: AbortSignal.timeout(METADATA_TIMEOUT_MS),
    });
    if (!res.ok) return null;
    return (await res.json()) as StrainMetadataPayload;
  } catch {
    return null;
  }
}

function ogImageUrl(slug: string): string {
  return `/api/og?strain=${encodeURIComponent(slug)}`;
}

export async function generateMetadata({
  searchParams,
}: {
  searchParams: Promise<{ strain?: string; view?: string }>;
}): Promise<Metadata> {
  const params = await searchParams;
  const slug = sanitizeSlug(params?.strain);

  // No strain in the URL — clean brand defaults pointing at the generic card.
  if (!slug) {
    return {
      title: SITE_NAME,
      description: DEFAULT_DESCRIPTION,
      openGraph: {
        title: SITE_NAME,
        description: DEFAULT_DESCRIPTION,
        siteName: SITE_NAME,
        type: "website",
        images: [{ url: "/api/og", width: 1200, height: 630, alt: SITE_NAME }],
      },
      twitter: {
        card: "summary_large_image",
        title: SITE_NAME,
        description: DEFAULT_DESCRIPTION,
        images: ["/api/og"],
      },
    };
  }

  const strain = await loadStrainMetadata(slug);
  const name = strain?.data?.name ?? strain?.label ?? slug;
  const rawTier = strain?.data?.trust_tier;
  const tier =
    rawTier === "VERIFIED" ||
    rawTier === "COMMUNITY_CONSENSUS" ||
    rawTier === "ANECDOTAL" ||
    rawTier === "CONTRADICTED"
      ? (rawTier as TrustTier)
      : undefined;
  const summary = String(strain?.data?.summary ?? "").replace(/\s+/g, " ").trim();
  const rawAliases = strain?.data?.aliases;
  const aliases = Array.isArray(rawAliases) ? rawAliases.map((a) => String(a)) : [];

  const title = `${name} — CRS-01`;
  // Lead with the strain's own observed description when one exists; otherwise
  // describe only what the record actually supports (tier + aliases).
  const description =
    summary ||
    [
      `${name} on CRS-01`,
      tier ? `${getTrustTierLabel(tier)} tier` : null,
      aliases.length > 0 ? `also known as ${aliases.slice(0, 3).join(", ")}` : null,
      // A policy statement, never a claim: the card shows lineage only where
      // the sources actually support it, so this is true for every strain.
      "Lineage shown only where public sources support it.",
    ]
      .filter(Boolean)
      .join(" · ");

  return {
    title,
    description,
    openGraph: {
      title,
      description,
      siteName: SITE_NAME,
      type: "website",
      images: [
        {
          url: ogImageUrl(slug),
          width: 1200,
          height: 630,
          alt: `${name} — CRS-01 lineage card`,
        },
      ],
    },
    twitter: {
      card: "summary_large_image",
      title,
      description,
      images: [ogImageUrl(slug)],
    },
  };
}

export default function Home() {
  return <StrainWorkspace />;
}
