// =============================================================================
// CRS-01 TypeScript Types — mirrors SPEC.md graph schema
// =============================================================================

// ---------------------------------------------------------------------------
// Trust Tiers
// ---------------------------------------------------------------------------

export type TrustTier =
  | "VERIFIED"
  | "COMMUNITY_CONSENSUS"
  | "ANECDOTAL"
  | "CONTRADICTED";

// ---------------------------------------------------------------------------
// Source kinds — how a source was observed (mirrors the backend's
// page_fetcher.classify_source_kind). Provenance only: a kind never implies a
// trust tier, and nothing here is fabricated when the field is absent.
// ---------------------------------------------------------------------------

export type SourceKind =
  | "forum_archive"
  | "forum_thread"
  | "lineage_db"
  | "archive_text"
  | "wiki"
  | "web"
  | "synthesized";

const SOURCE_KIND_LABELS: Record<SourceKind, string> = {
  forum_archive: "Archived Forum",
  forum_thread: "Forum Thread",
  lineage_db: "Lineage DB",
  archive_text: "Internet Archive",
  wiki: "Wikipedia",
  synthesized: "AI Synthesis",
  web: "Web",
};

/** Reader-facing label for a source kind; null for absent/unknown kinds so
 * callers can omit the chip entirely rather than invent a category. */
export function getSourceKindLabel(kind?: string | null): string | null {
  if (!kind) return null;
  return SOURCE_KIND_LABELS[kind as SourceKind] ?? null;
}

const PRIMARY_HISTORY_KINDS = new Set<SourceKind>([
  "forum_archive",
  "forum_thread",
  "lineage_db",
  "archive_text",
]);

/** True for the source kinds a historian treats as primary evidence:
 * forums (live or archived), dedicated lineage databases, and archived
 * texts. Generic web pages, wikis, and AI synthesis are not. */
export function isPrimaryHistorySource(kind?: string | null): boolean {
  return !!kind && PRIMARY_HISTORY_KINDS.has(kind as SourceKind);
}

// ---------------------------------------------------------------------------
// Neighborhood response (GET /api/v1/graph/strains/{slug}/neighborhood)
// ---------------------------------------------------------------------------

export interface NeighborhoodNode {
  id: string;
  type: "Strain" | "Person" | "Claim" | "Source" | "Archive";
  label: string;
  data: {
    name?: string;
    slug?: string;
    aliases?: string[];
    handle?: string;
    platform?: string;
    display_name?: string;
    type?: "LINEAGE" | "TERPENE" | "EFFECT" | "YIELD" | "METRIC";
    value?: string;
    child_slug?: string;
    claimType?: string;
    trust_tier: TrustTier;
    confidence: number;
    origin?: string;
    // Human-curation provenance (present when origin === 'curated'):
    // the tier was set by a person, never by the pipeline.
    curated_tier?: TrustTier | null;
    curated_note?: string | null;
    curated_at?: number | null;
    relation?: string;
    image_url?: string;
    summary?: string;
    // Source provenance (Phase B): how the claim's source was classified and
    // any author/publish metadata the source page itself exposed. All null
    // when unobserved — never synthesized here.
    source_kind?: SourceKind | string | null;
    author_handle?: string | null;
    published_at?: string | null;
    // Archived copy of the source URL; null means exactly "no capture on
    // record", never "we didn't check".
    wayback_url?: string | null;
    // Provenance of a mined summary (verbatim lead of one source snippet).
    // Null for LLM/human-written text — attribution exists only when the
    // words were mined from raw evidence.
    summary_source_url?: string | null;
    summary_source_title?: string | null;
    // Page title of a claim's source (joined from the sources table) —
    // null for provider pseudo-URLs that have no sources row.
    source_title?: string | null;
    breeder?: string;
    source_url?: string;
    excerpt?: string;
    // Freshness — epoch seconds for when the strain entered the KB and when
    // research last touched it. Absent timestamps stay absent (never faked).
    first_seen?: number | null;
    last_researched?: number | null;
    props?: Record<string, unknown>;
    [key: string]: unknown;
  };
}

export interface NeighborhoodEdge {
  id: string;
  source: string;
  target: string;
  type: string;
  data?: {
    agreement?: string;
    color?: string;
    sources?: string[];
    source_domains?: string[];
    /** female | male | parent when non-quarantined sources agree; unset otherwise. */
    role?: "female" | "male" | "parent" | null;
    [key: string]: unknown;
  };
}

export interface NeighborhoodResponse {
  slug: string;
  depth: number;
  center_node_id: string;
  nodes: NeighborhoodNode[];
  edges: NeighborhoodEdge[];
  stats: {
    node_count: number;
    edge_count: number;
    trust_distribution: Record<string, number>;
    // DISTINCT non-empty source URLs across every edge + claim in this
    // payload, and their independent registrable domains.
    sources_consulted?: number;
    independent_domains?: number;
    subject_sources_count?: number;
    subject_independent_domains?: number;
    node_types: Record<string, number>;
  };
  cached_at: number;
}

// ---------------------------------------------------------------------------
// Evidence & conflict drill-down (GET /api/v1/graph/strains/{slug}/evidence
// and /conflicts) — the raw rows behind every derived verdict
// ---------------------------------------------------------------------------

/** One raw lineage observation (append-only lineage_sources row). */
export interface EvidenceObservation {
  sourceUrl: string;
  sourceTitle: string;
  engine: string;
  confidence: number;
  excerpt: string;
  observedAt: number;
  /** Captured Wayback copy of the source, when archive.org had one.
   * Absent/NULL means exactly "no capture on record". */
  waybackUrl?: string | null;
  /** Source provenance — absent/null when unobserved. */
  sourceKind?: SourceKind | string | null;
  authorHandle?: string | null;
  publishedAt?: string | null;
}

/** The edge aggregate plus EVERY non-quarantined observation for a parent. */
export interface EvidenceEdge {
  parent: string;
  parentName: string;
  agreement: "multi_source" | "single_source" | "disagreement" | null;
  sourceCount: number;
  domainCount: number;
  sourceDomains: string[];
  avgConfidence: number;
  role?: "female" | "male" | "parent" | null;
  observations: EvidenceObservation[];
}

export interface QuarantinedObservation {
  childSlug: string;
  parent: string;
  rawParentSlug: string;
  parentName: string;
  sourceUrl: string;
  sourceTitle: string;
  engine: string;
  confidence: number;
  excerpt: string;
  observedAt: number;
  role?: "female" | "male" | "parent" | null;
  quarantineReason?: string | null;
  waybackUrl?: string | null;
  sourceKind?: SourceKind | string | null;
}

export interface EvidenceResponse {
  slug: string;
  childName: string;
  edges: EvidenceEdge[];
  quarantinedObservations?: QuarantinedObservation[];
}

// ---------------------------------------------------------------------------
// Pending-parent gate queue (GET /graph/parents/pending,
// POST /graph/parents/{slug}/resolve)
// ---------------------------------------------------------------------------

export interface PendingParentObservation {
  childSlug: string;
  sourceUrl: string;
  sourceTitle: string;
  engine: string;
  excerpt: string;
  confidence: number;
  observedAt: number;
}

export interface PendingParentEntry {
  parentSlug: string;
  parentName: string;
  observationCount: number;
  children: PendingParentObservation[];
}

export interface PendingParentsResponse {
  totalObservations: number;
  totalParents: number;
  limit: number;
  parents: PendingParentEntry[];
}

export interface ResolveParentResponse {
  displayName: string;
  resolvedObservations: number;
  children: string[];
  aliasOf: string | null;
  aliases: string[];
}

export interface LlmRuntimeStatus {
  configured: boolean;
  model: string | null;
  host: string | null;
  status: "ok" | "error" | "unconfigured";
  lastError: string | null;
  lastErrorAt: number | null;
  lastOkAt: number | null;
}

export interface RuntimeDiagnostics {
  providers: string[];
  searxngConfigured: boolean;
  searxngEngines: string;
  waybackAutolookup: boolean;
  llm: LlmRuntimeStatus;
}

export interface GraphStatsResponse {
  totalNodes: number;
  totalEdges: number;
  totalSources: number;
  totalClaims: number;
  researchRuns: number;
  pendingParentObservations: number;
  nodeTypes: Record<string, number>;
  trustDistribution: Record<string, number>;
  llmSpend?: {
    calls: number;
    promptTokens: number;
    completionTokens: number;
    totalTokens: number;
  };
  providerCache?: {
    hits: number;
    misses: number;
    stores: number;
    entries: number;
    hitRate: number | null;
    ttlSeconds: number;
  };
  runtime?: RuntimeDiagnostics;
}

/** One source backing one asserted parent-set. */
export interface ConflictSource {
  url: string;
  title: string;
  engine: string;
  observedAt: number;
}

/** One asserted parent-set ("GSC × OG Kush") and the sources asserting it. */
export interface ConflictTuple {
  parents: string[];
  parentNames: string[];
  sources: ConflictSource[];
}

/** A group of mutually-conflicting parent-set assertions. */
export interface StrainConflict {
  child: string;
  childName: string;
  summary: string;
  tuples: ConflictTuple[];
}

export interface ConflictsResponse {
  slug: string;
  conflictCount: number;
  conflicts: StrainConflict[];
}

// ---------------------------------------------------------------------------
// Curation loop (POST /graph/strains/{slug}/review and
// POST /graph/observations/quarantine) — the human path to VERIFIED
// ---------------------------------------------------------------------------

/** A strain node as returned by /graph/strains/{slug} (and the review route). */
export interface StrainNodeResponse {
  id: string;
  type: string;
  label: string;
  data: {
    name: string;
    slug: string;
    aliases?: string[];
    trust_tier: TrustTier;
    confidence: number;
    origin: string;
    curated_tier?: TrustTier | null;
    curated_note?: string | null;
    curated_at?: number | null;
    relation?: string;
    summary?: string | null;
    summary_source_url?: string | null;
    summary_source_title?: string | null;
    image_url?: string | null;
    props?: Record<string, unknown>;
  };
}

/** Tiers a human curator may assign. CONTRADICTED is data-derived only. */
export const CURATABLE_TIERS: TrustTier[] = [
  "VERIFIED",
  "COMMUNITY_CONSENSUS",
  "ANECDOTAL",
];

/** Updated strain + edge state after a quarantine flip. */
export interface QuarantineResponse {
  slug: string;
  name: string;
  trustTier: TrustTier | null;
  confidence: number | null;
  origin: string | null;
  curatedTier?: TrustTier | null;
  quarantined: boolean;
  edge: {
    parent: string;
    remainingObservations: number;
    agreement: string | null;
    sourceCount: number;
    domainCount: number;
  };
}

// ---------------------------------------------------------------------------
// Research stages (agent progress)
// ---------------------------------------------------------------------------

export interface StageInfo {
  agent: string;
  label: string;
  status: string;
  summary: string;
  details?: unknown[];
}

// ---------------------------------------------------------------------------
// Research lineage claim — THE one claim shape. POST /research/submit's
// run.lineage_claims and GET /research/by-strain's claims[].claim both
// speak it; nothing else may mint a second claim format.
// ---------------------------------------------------------------------------

export interface LineageClaim {
  child: string;
  parent_a: string;
  parent_b: string;
  extra_parents: string[];
  source_url: string;
  source_title: string;
  source_engine: string;
  snippet_excerpt: string;
  confidence: number;
  /** Backend-computed tier — the server is the only tier authority.
   * Missing means "not yet derived"; the frontend then shows ANECDOTAL. */
  tier?: TrustTier;
}

// ---------------------------------------------------------------------------
// API Responses
// ---------------------------------------------------------------------------

export interface HealthStatus {
  status: "ok" | "degraded" | "error";
  version: string;
  timestamp: string;
}

// ---------------------------------------------------------------------------
// Trust Tier Helpers
// ---------------------------------------------------------------------------

export const TRUST_TIER_META: Record<
  TrustTier,
  { label: string; color: string; badge: string; description: string }
> = {
  VERIFIED: {
    label: "Verified",
    color: "#D4A017",
    badge: "VERIFIED",
    description: "Assigned by human curators only — never automatically",
  },
  COMMUNITY_CONSENSUS: {
    label: "Community Consensus",
    color: "#2DD4BF",
    badge: "COMMUNITY",
    description: "2+ independent domains agree on the lineage",
  },
  ANECDOTAL: {
    label: "Anecdotal",
    color: "#94A3B8",
    badge: "ANECDOTAL",
    description: "Single source on file; treat with caution",
  },
  CONTRADICTED: {
    label: "Contradicted",
    color: "#EF4444",
    badge: "CONTRADICTED",
    description: "Sources assert conflicting parent sets",
  },
};

export function getTrustTierColor(tier?: TrustTier): string {
  if (!tier) return "#94A3B8";
  return TRUST_TIER_META[tier]?.color ?? "#94A3B8";
}

export function getTrustTierLabel(tier?: TrustTier): string {
  if (!tier) return TRUST_TIER_META.ANECDOTAL.label;
  return TRUST_TIER_META[tier]?.label ?? tier;
}

/**
 * Honest fallback for display labels on a neighborhood node: without a
 * recorded trust_tier nothing above ANECDOTAL may be asserted.
 */
export function nodeKindLabel(node: { type: string }): string {
  if (node.type === "Claim") return "CLAIM";
  if (node.type === "Person") return "BREEDER";
  return "STRAIN";
}

/**
 * Hostname of a source URL for domain chips (e.g. `seedfinder.de`).
 * Mirrors the backend's `_domain()`: lowercase, www-stripped, URL itself
 * as fallback when parsing fails.
 *
 * Archive wrappers unwrap to the ORIGINAL page's host (matching
 * `backend/src/graph/agreement.py`): `web.archive.org/web/2011/…/overgrow.com`
 * shows `overgrow.com`, so an archived forum is identified by the forum it
 * captured, not by the archive that holds it.
 */
const WAYBACK_URL_RE =
  /^https?:\/\/web\.archive\.org\/web\/(\d{4,14})(?:[a-z_]{0,6})?\/(.+)$/i;

// Hash-style archive mirrors (archive.ph/<hash>) carry no recoverable original
// URL, so they stay as-is — same as the backend. Only a mirror that embeds a
// real `http(s)://` URL in its path unwraps.
const ARCHIVE_MIRROR_HOSTS = new Set([
  "archive.ph",
  "archive.is",
  "archive.today",
  "archive.md",
  "archive.vn",
  "archive.fo",
  "archive.li",
]);

/** Strict HTTP(S) guard for external links: only ever lets a real web URL
 * become an `<a href>`. Anything else (`tavily://…`, `javascript:`, `data:`, a
 * relative path) must be rendered as plain text. Fail-closed by design. */
export function isSafeHttpUrl(url?: string | null): url is string {
  if (!url) return false;
  try {
    const protocol = new URL(url).protocol;
    return protocol === "http:" || protocol === "https:";
  } catch {
    return false;
  }
}

/** Unwrap exactly ONE archive wrapper (Wayback or a mirror that embeds a real
 * URL), or return the input unchanged. */
export function unwrapArchiveOnce(url: string): string {
  const raw = (url || "").trim();
  const wayback = WAYBACK_URL_RE.exec(raw);
  if (wayback) {
    const inner = wayback[2].trim();
    return /^[a-z][a-z0-9+.\-]*:\/\//i.test(inner) ? inner : `http://${inner}`;
  }
  try {
    const parsed = new URL(raw);
    if (ARCHIVE_MIRROR_HOSTS.has(parsed.hostname.toLowerCase())) {
      const embedded = /https?:\/\//i.exec(parsed.pathname);
      if (embedded) return parsed.pathname.slice(embedded.index);
    }
  } catch {
    // Not a parseable URL — fall through and return the input unchanged.
  }
  return raw;
}

/** Unwrap nested archive wrappers (a Wayback capture of an archive mirror of a
 * forum, etc.), bounded to `maxDepth` hops so a pathological URL cannot ping
 * around forever. Mirrors `backend/src/graph/agreement.py`. */
export function unwrapArchiveUrl(url: string, maxDepth = 5): string {
  let current = (url || "").trim();
  for (let hop = 0; hop < maxDepth; hop += 1) {
    const next = unwrapArchiveOnce(current);
    if (next === current) return current;
    current = next;
  }
  return current;
}

export function sourceDomain(url: string): string {
  const raw = (url || "").trim();
  // Provider-synthesized pseudo-URLs (tavily://answer/..., perplexity://...)
  // are never web domains — return "" so callers never render "answer" or
  // count them toward independent domains.
  if (!isSafeHttpUrl(raw)) return "";
  const hostnameOf = (candidate: string): string | null => {
    try {
      const host = new URL(candidate).hostname.toLowerCase();
      return host.startsWith("www.") ? host.slice(4) : host;
    } catch {
      return null;
    }
  };
  const unwrapped = unwrapArchiveUrl(raw);
  // Still wrapped after the hop budget means we cannot say which page this
  // really captured. Fail closed to "" rather than let it masquerade as
  // web.archive.org / archive.org.
  if (unwrapArchiveOnce(unwrapped) !== unwrapped) return "";
  return hostnameOf(unwrapped) ?? hostnameOf(raw) ?? "";
}

/** Strip raw scraped Markdown heading prefixes ("## Key Takeaways ") and
 * redundant leading "Summary:" labels from stored strain summaries. */
export function cleanSummaryText(summary?: string | null): string {
  if (!summary) return "";
  let s = summary.replace(/\r?\n+/g, " ").trim();
  s = s.replace(/^#{1,6}\s+(?:Key Takeaways|Overview|Summary|Description|Introduction|About)\b[:\s-]*/i, "");
  s = s.replace(/^#{1,6}\s+/g, "");
  s = s.replace(/^Summary:\s*/i, "");
  s = s.replace(/\*\*([^*]+)\*\*/g, "$1");
  return s.replace(/\s+/g, " ").trim();
}

/** True when a Claim node in a neighborhood belongs directly to the subject strain
 * (never a depth-2 neighbor strain). */
export function isSubjectClaimNode(
  node: NeighborhoodNode,
  response: NeighborhoodResponse
): boolean {
  if (node.type !== "Claim") return false;
  if (node.data.child_slug) {
    return node.data.child_slug === response.center_node_id;
  }
  return response.edges.some(
    (e) =>
      e.type === "ABOUT_STRAIN" &&
      e.source === node.id &&
      e.target === response.center_node_id
  );
}

/** True when the subject strain has at least one recorded lineage edge
 * (or a human-curated verdict). Strains with 0 parent edges and no curation
 * have no lineage verdict yet. */
export function subjectHasLineage(response: NeighborhoodResponse): boolean {
  const center = response.nodes.find((n) => n.id === response.center_node_id);
  if (center?.data.origin === "curated") return true;
  return response.edges.some(
    (e) => e.type === "CHILD_OF" && e.source === response.center_node_id
  );
}

/** Deduplicate identical/case-variant Claim nodes (e.g. "GMO = ..." vs "gmo = ...",
 * or 3 identical neighbor claims for Jack Herer), keeping subject claims first,
 * then properly-capitalized strings, then highest confidence. */
export function dedupeClaimNodes(
  claims: NeighborhoodNode[],
  response: NeighborhoodResponse
): NeighborhoodNode[] {
  const ranked = [...claims].sort((a, b) => {
    const sa = isSubjectClaimNode(a, response) ? 0 : 1;
    const sb = isSubjectClaimNode(b, response) ? 0 : 1;
    if (sa !== sb) return sa - sb;
    const va = String(a.data.value ?? a.label ?? "").trim();
    const vb = String(b.data.value ?? b.label ?? "").trim();
    const ca = /^[A-Z]/.test(va) ? 0 : 1;
    const cb = /^[A-Z]/.test(vb) ? 0 : 1;
    if (ca !== cb) return ca - cb;
    return (
      (b.data.confidence ?? 0.5) - (a.data.confidence ?? 0.5) ||
      a.id.localeCompare(b.id)
    );
  });
  const seen = new Set<string>();
  const out: NeighborhoodNode[] = [];
  for (const c of ranked) {
    const key = String(c.data.value ?? c.label ?? "")
      .trim()
      .toLowerCase()
      .replace(/\s+/g, " ");
    if (!key || seen.has(key)) continue;
    seen.add(key);
    out.push(c);
  }
  return out;
}