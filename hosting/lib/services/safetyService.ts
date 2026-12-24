import { APIClient } from '../api/APIClient';
import { getApiBrowserBaseURL } from '../api/backendBaseUrl';

// Client for the Vision-Zero / safety-analytics read tier
// (backend/app/routers/analysis.py, backend/app/models/analysis.py):
// - GET /api/v1/analytics/safety/vru?feed_id=&hours= -> VRUConflictSummary
// - GET /api/v1/analytics/safety/vru-network?hours=&bucket_m= -> VRUNetworkResponse
// - GET /api/v1/analytics/safety/events?hours= -> SafetyEventStats
// - GET /api/v1/analytics/incidents/lifecycle?hours= -> IncidentLifecycleStats
// All four degrade server-side (empty shape / `error` field), not 500; the
// fetchers below return null only on transport failure, and every helper is
// total over missing/partial payloads so a disabled tier renders an honest
// empty state instead of throwing.

export interface VRUConflictSummary {
  hours: number;
  feed_id?: string | null;
  total: number;
  by_feed: Record<string, number>;
  by_vru_class: Record<string, number>;
  by_severity: Record<string, number>;
  top_conflicts: Array<{ vehicle_id?: string | null; conflicts?: number | null }>;
  mean_ttc_sec?: number | null;
  conflict_rate: {
    conflicts?: number;
    exposure_mean_vru?: number | null;
    conflicts_per_1000_exposure?: number | null;
    [key: string]: unknown;
  };
  provenance?: { method?: string; geometry?: string; confidence?: string };
}

export interface VRUNetworkResponse {
  hours: number;
  bucket_m: number;
  corridors: Record<
    string,
    {
      conflicts?: number;
      feeds?: string[];
      exposure_mean_vru?: number | null;
      conflicts_per_1000_exposure?: number | null;
    }
  >;
  labels: Record<
    string,
    {
      label?: string;
      road_id?: string | null;
      road_name?: string | null;
      chainage_m?: number | null;
      bucket_m?: number | null;
      feed_id?: string | null;
    }
  >;
  total_conflicts: number;
  provenance?: { method?: string; exposure?: string; confidence?: string };
  error?: string | null;
}

export interface SafetyEventStats {
  hours: number;
  by_feed: Record<
    string,
    {
      events?: number;
      subtypes?: Record<string, number>;
      events_per_1000_vehicles?: number | null;
    }
  >;
  total_events: number;
  vehicles_observed?: number;
  events_per_1000_vehicles?: number | null;
  error?: string | null;
}

export interface IncidentLifecycleStats {
  hours: number;
  total: number;
  open: number;
  closed: number;
  by_severity?: Record<string, number>;
  mean_seconds_to_last_update?: number | null;
  median_seconds_to_last_update?: number | null;
  error?: string | null;
}

function client(): APIClient {
  return APIClient.getInstance({ baseURL: getApiBrowserBaseURL() });
}

function finite(v: unknown): number | null {
  if (v === null || v === undefined || v === '') return null;
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? n : null;
}

// Pure: non-zero count entries sorted descending (ties alphabetical).
export function sortedCounts(counts?: Record<string, number> | null): Array<{ key: string; count: number }> {
  if (!counts) return [];
  return Object.entries(counts)
    .map(([key, raw]) => ({ key, count: finite(raw) ?? 0 }))
    .filter((row) => row.count > 0)
    .sort((a, b) => b.count - a.count || a.key.localeCompare(b.key));
}

// Pure: one row per corridor with its label resolved from `labels`.
export interface CorridorRow {
  key: string;
  label: string;
  conflicts: number;
  feeds: string[];
  rate: number | null;
}

export function corridorRows(network?: VRUNetworkResponse | null): CorridorRow[] {
  if (!network?.corridors) return [];
  return Object.entries(network.corridors)
    .map(([key, entry]) => ({
      key,
      label: network.labels?.[key]?.label || key,
      conflicts: finite(entry?.conflicts) ?? 0,
      feeds: Array.isArray(entry?.feeds) ? entry.feeds.filter((f): f is string => typeof f === 'string') : [],
      rate: finite(entry?.conflicts_per_1000_exposure),
    }))
    .sort((a, b) => b.conflicts - a.conflicts || a.label.localeCompare(b.label));
}

// Pure: per-feed safety-event rows sorted descending, subtypes resolved.
export interface EventFeedRow {
  feed: string;
  events: number;
  rate: number | null;
  subtypes: Array<{ key: string; count: number }>;
}

export function eventRows(stats?: SafetyEventStats | null): EventFeedRow[] {
  if (!stats?.by_feed) return [];
  return Object.entries(stats.by_feed)
    .map(([feed, entry]) => ({
      feed,
      events: finite(entry?.events) ?? 0,
      rate: finite(entry?.events_per_1000_vehicles),
      subtypes: sortedCounts(entry?.subtypes),
    }))
    .sort((a, b) => b.events - a.events || a.feed.localeCompare(b.feed));
}

// Pure: "1m 30s" style duration from seconds; "—" when unknown/negative.
export function formatDuration(seconds?: number | null): string {
  const s = finite(seconds);
  if (s === null || s < 0) return '—';
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) {
    const m = Math.floor(s / 60);
    const rem = Math.round(s % 60);
    return rem > 0 ? `${m}m ${rem}s` : `${m}m`;
  }
  const h = Math.floor(s / 3600);
  const m = Math.round((s % 3600) / 60);
  return m > 0 ? `${h}h ${m}m` : `${h}h`;
}

// Pure: fixed 1-decimal rate/ratio or "—" when absent.
export function formatRate(value?: number | null, suffix = ''): string {
  const v = finite(value);
  if (v === null) return '—';
  return `${v.toFixed(1)}${suffix}`;
}

// Pure: integer-ish count or "—".
export function formatCount(value?: number | null): string {
  const v = finite(value);
  if (v === null) return '—';
  return Number.isInteger(v) ? String(v) : v.toFixed(1);
}

export async function fetchVruSummary(hours: number, feedId?: string): Promise<VRUConflictSummary | null> {
  try {
    const params: Record<string, string> = { hours: String(hours) };
    if (feedId) params.feed_id = feedId;
    return await client().get<VRUConflictSummary>('/api/v1/analytics/safety/vru', params, { silent: true });
  } catch {
    return null;
  }
}

export async function fetchVruNetwork(hours: number, bucketM = 100): Promise<VRUNetworkResponse | null> {
  try {
    return await client().get<VRUNetworkResponse>(
      '/api/v1/analytics/safety/vru-network',
      { hours: String(hours), bucket_m: String(bucketM) },
      { silent: true }
    );
  } catch {
    return null;
  }
}

export async function fetchSafetyEvents(hours: number): Promise<SafetyEventStats | null> {
  try {
    return await client().get<SafetyEventStats>(
      '/api/v1/analytics/safety/events',
      { hours: String(hours) },
      { silent: true }
    );
  } catch {
    return null;
  }
}

export async function fetchIncidentLifecycle(hours: number): Promise<IncidentLifecycleStats | null> {
  try {
    return await client().get<IncidentLifecycleStats>(
      '/api/v1/analytics/incidents/lifecycle',
      { hours: String(hours) },
      { silent: true }
    );
  } catch {
    return null;
  }
}
