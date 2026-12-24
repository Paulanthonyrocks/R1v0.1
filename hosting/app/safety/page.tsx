"use client";

import React, { useCallback, useEffect, useMemo, useState } from 'react';
import AuthGuard from '@/components/auth/AuthGuard';
import DashboardShell from '@/components/dashboard/DashboardShell';
import { UserRole } from '@/lib/auth/roles';
import { cn } from '@/lib/utils';
import {
  Activity,
  AlertTriangle,
  Clock,
  Loader2,
  MapPin,
  RefreshCw,
  ShieldCheck,
  Users,
} from 'lucide-react';
import {
  IncidentLifecycleStats,
  SafetyEventStats,
  VRUConflictSummary,
  VRUNetworkResponse,
  corridorRows,
  eventRows,
  fetchIncidentLifecycle,
  fetchSafetyEvents,
  fetchVruNetwork,
  fetchVruSummary,
  formatCount,
  formatDuration,
  formatRate,
  sortedCounts,
} from '@/lib/services/safetyService';

const HOUR_OPTIONS: Array<{ value: number; label: string }> = [
  { value: 24, label: '24H' },
  { value: 72, label: '3D' },
  { value: 168, label: '7D' },
];

function PanelCard({
  title,
  icon,
  children,
  className,
}: {
  title: string;
  icon: React.ReactNode;
  children: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={cn('matrix-card p-0 overflow-hidden', className)}>
      <div className="matrix-card-header bg-lcd-text/10">
        <div className="flex items-center gap-2 uppercase">
          {icon}
          <span>{title}</span>
        </div>
      </div>
      <div className="p-5 bg-lcd-text/[0.02]">{children}</div>
    </div>
  );
}

function EmptyNote({ label }: { label: string }) {
  return (
    <p className="text-[11px] font-bold uppercase tracking-wider opacity-40 py-6 text-center">
      {label}
    </p>
  );
}

function BreakdownBars({
  rows,
  emptyLabel,
  accent = 'bg-lcd-text',
}: {
  rows: Array<{ key: string; count: number }>;
  emptyLabel: string;
  accent?: string;
}) {
  if (rows.length === 0) return <EmptyNote label={emptyLabel} />;
  const max = rows[0]?.count || 1;
  return (
    <div className="space-y-3">
      {rows.map((row) => (
        <div key={row.key} className="space-y-1">
          <div className="flex items-center justify-between text-[11px] font-bold uppercase tracking-wider">
            <span className="truncate">{row.key.replace(/_/g, ' ')}</span>
            <span className="opacity-70 tabular-nums">{row.count}</span>
          </div>
          <div className="h-2 w-full border border-lcd-text/20 bg-black/20">
            <div
              className={cn('h-full', accent)}
              style={{ width: `${Math.max(4, Math.round((row.count / max) * 100))}%` }}
            />
          </div>
        </div>
      ))}
    </div>
  );
}

function StatTile({
  label,
  value,
  sublabel,
  icon,
}: {
  label: string;
  value: string;
  sublabel: string;
  icon: React.ReactNode;
}) {
  return (
    <div className="matrix-card p-4">
      <div className="flex items-center justify-between text-[10px] font-bold uppercase tracking-widest opacity-60">
        <span>{label}</span>
        {icon}
      </div>
      <div className="text-3xl font-black tracking-tighter mt-2 tabular-nums">{value}</div>
      <div className="text-[10px] font-bold uppercase tracking-wider opacity-50 mt-1 truncate" title={sublabel}>
        {sublabel}
      </div>
    </div>
  );
}

export default function SafetyPage() {
  const [hours, setHours] = useState<number>(24);
  const [vru, setVru] = useState<VRUConflictSummary | null>(null);
  const [network, setNetwork] = useState<VRUNetworkResponse | null>(null);
  const [events, setEvents] = useState<SafetyEventStats | null>(null);
  const [lifecycle, setLifecycle] = useState<IncidentLifecycleStats | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadedOnce, setLoadedOnce] = useState(false);
  const [updatedAt, setUpdatedAt] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [v, n, e, l] = await Promise.all([
        fetchVruSummary(hours),
        fetchVruNetwork(hours),
        fetchSafetyEvents(hours),
        fetchIncidentLifecycle(hours),
      ]);
      setVru(v);
      setNetwork(n);
      setEvents(e);
      setLifecycle(l);
      setUpdatedAt(
        new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
      );
    } finally {
      setLoading(false);
      setLoadedOnce(true);
    }
  }, [hours]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- initial backend load on mount/hours change + 60s polling; the sanctioned effect use
    void load();
    const interval = setInterval(() => {
      if (!document.hidden) void load();
    }, 60000);
    return () => clearInterval(interval);
  }, [load]);

  const vruClasses = useMemo(() => sortedCounts(vru?.by_vru_class), [vru]);
  const vruSeverities = useMemo(() => sortedCounts(vru?.by_severity), [vru]);
  const vruFeeds = useMemo(() => sortedCounts(vru?.by_feed), [vru]);
  const corridors = useMemo(() => corridorRows(network), [network]);
  const feedRows = useMemo(() => eventRows(events), [events]);
  const lifecycleSeverities = useMemo(() => sortedCounts(lifecycle?.by_severity), [lifecycle]);
  const rate = vru?.conflict_rate;
  const allUnreachable = loadedOnce && !loading && !vru && !network && !events && !lifecycle;

  return (
    <AuthGuard requiredRole={UserRole.PLANNER}>
      <DashboardShell>
        <div className="retro-title-container">
          <div className="flex flex-col md:flex-row justify-between items-end gap-4">
            <div>
              <h1 className="text-5xl font-black uppercase tracking-tighter font-lcd matrix-glow text-lcd-text mb-1">
                Vision Zero
              </h1>
              <div className="flex items-center gap-2">
                <span className="terminal-text text-[10px]">
                  AUTH.ANALYST // VRU_CONFLICT_TIER_ENABLED
                </span>
              </div>
            </div>
            <div className="flex items-center gap-3">
              <div className="flex bg-lcd-text/5 p-1 border-2 border-lcd-text">
                {HOUR_OPTIONS.map((opt) => (
                  <button
                    key={opt.value}
                    onClick={() => setHours(opt.value)}
                    className={cn(
                      'px-4 py-2 text-[10px] font-black uppercase tracking-widest transition-colors',
                      hours === opt.value
                        ? 'bg-lcd-text text-lcd-bg'
                        : 'text-lcd-text/60 hover:text-lcd-text hover:bg-lcd-text/10'
                    )}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
              <button
                onClick={() => void load()}
                className="matrix-btn-sleek h-12 px-6"
                disabled={loading}
              >
                <RefreshCw className={cn('mr-2 h-4 w-4', loading && 'animate-spin')} />
                RESYNC
              </button>
            </div>
          </div>
        </div>

        {allUnreachable && (
          <div className="matrix-card p-4 mb-6 border-2 border-red-600/60 bg-red-600/10 text-red-500 text-[11px] font-black uppercase tracking-widest flex items-center gap-2">
            <AlertTriangle size={14} /> Safety analytics unreachable // backend not responding
          </div>
        )}

        {loading && !loadedOnce ? (
          <div className="matrix-card py-24 flex flex-col items-center justify-center border-dashed border-4 opacity-30">
            <Loader2 className="animate-spin h-12 w-12 mb-4" />
            <p className="tracking-[0.5em] font-black text-2xl uppercase">Scanning Safety Streams...</p>
          </div>
        ) : (
          <>
            <div className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-6 gap-4 mb-6">
              <StatTile
                label="VRU Conflicts"
                value={formatCount(vru?.total)}
                sublabel={`${hours}h window`}
                icon={<Users size={12} />}
              />
              <StatTile
                label="Conflict Rate"
                value={formatRate(rate?.conflicts_per_1000_exposure)}
                sublabel={`per 1k mean VRU // exposure ${formatRate(rate?.exposure_mean_vru)}`}
                icon={<Activity size={12} />}
              />
              <StatTile
                label="Mean TTC"
                value={formatRate(vru?.mean_ttc_sec, 's')}
                sublabel="pixel-space until calibrated"
                icon={<Clock size={12} />}
              />
              <StatTile
                label="Safety Events"
                value={formatCount(events?.total_events)}
                sublabel={`${formatRate(events?.events_per_1000_vehicles)} /1k veh // ${formatCount(events?.vehicles_observed)} observed`}
                icon={<ShieldCheck size={12} />}
              />
              <StatTile
                label="Open Incidents"
                value={formatCount(lifecycle?.open)}
                sublabel={`total ${formatCount(lifecycle?.total)} // closed ${formatCount(lifecycle?.closed)}`}
                icon={<AlertTriangle size={12} />}
              />
              <StatTile
                label="Update Latency"
                value={formatDuration(lifecycle?.median_seconds_to_last_update)}
                sublabel={`median // mean ${formatDuration(lifecycle?.mean_seconds_to_last_update)}`}
                icon={<Clock size={12} />}
              />
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-6">
              <PanelCard title="VRU Conflicts // Vulnerable Class" icon={<Users size={14} />}>
                <BreakdownBars rows={vruClasses} emptyLabel="No VRU conflicts in window" />
              </PanelCard>
              <PanelCard title="VRU Conflicts // Severity (TTC)" icon={<AlertTriangle size={14} />}>
                <BreakdownBars rows={vruSeverities} emptyLabel="No severity data in window" accent="bg-red-500/80" />
              </PanelCard>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-6">
              <PanelCard title="Network Corridors // Ranked" icon={<MapPin size={14} />}>
                {corridors.length === 0 ? (
                  <EmptyNote label="No corridor conflicts in window" />
                ) : (
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-[11px] font-bold uppercase tracking-wider">
                      <thead className="opacity-50 text-[10px]">
                        <tr className="border-b border-lcd-text/20">
                          <th className="py-2 pr-3">Corridor</th>
                          <th className="py-2 pr-3 text-right">Conflicts</th>
                          <th className="py-2 pr-3 text-right">/1k exp.</th>
                          <th className="py-2">Feeds</th>
                        </tr>
                      </thead>
                      <tbody>
                        {corridors.map((row) => (
                          <tr key={row.key} className="border-b border-lcd-text/10">
                            <td className="py-2 pr-3 truncate max-w-[220px]" title={row.label}>{row.label}</td>
                            <td className="py-2 pr-3 text-right tabular-nums">{formatCount(row.conflicts)}</td>
                            <td className="py-2 pr-3 text-right tabular-nums">{formatRate(row.rate)}</td>
                            <td className="py-2 opacity-70 truncate max-w-[180px]" title={row.feeds.join(', ')}>
                              {row.feeds.length > 0 ? row.feeds.join(', ') : '—'}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </PanelCard>

              <PanelCard title="Top Conflict Vehicles" icon={<AlertTriangle size={14} />}>
                {vru && vru.top_conflicts.length > 0 ? (
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-[11px] font-bold uppercase tracking-wider">
                      <thead className="opacity-50 text-[10px]">
                        <tr className="border-b border-lcd-text/20">
                          <th className="py-2 pr-3">Vehicle ID</th>
                          <th className="py-2 text-right">Conflicts</th>
                        </tr>
                      </thead>
                      <tbody>
                        {vru.top_conflicts.map((row, idx) => (
                          <tr key={`${row.vehicle_id ?? 'unknown'}-${idx}`} className="border-b border-lcd-text/10">
                            <td className="py-2 pr-3 truncate max-w-[260px]">{row.vehicle_id ?? 'UNKNOWN'}</td>
                            <td className="py-2 text-right tabular-nums">{formatCount(row.conflicts)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <EmptyNote label="No conflict vehicles in window" />
                )}
              </PanelCard>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 mb-6">
              <PanelCard title="Safety Events // Per Feed" icon={<ShieldCheck size={14} />}>
                {feedRows.length === 0 ? (
                  <EmptyNote label="No safety events recorded in window" />
                ) : (
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-[11px] font-bold uppercase tracking-wider">
                      <thead className="opacity-50 text-[10px]">
                        <tr className="border-b border-lcd-text/20">
                          <th className="py-2 pr-3">Feed</th>
                          <th className="py-2 pr-3 text-right">Events</th>
                          <th className="py-2 pr-3 text-right">/1k veh</th>
                          <th className="py-2">Subtypes</th>
                        </tr>
                      </thead>
                      <tbody>
                        {feedRows.map((row) => (
                          <tr key={row.feed} className="border-b border-lcd-text/10">
                            <td className="py-2 pr-3 truncate max-w-[140px]">{row.feed}</td>
                            <td className="py-2 pr-3 text-right tabular-nums">{formatCount(row.events)}</td>
                            <td className="py-2 pr-3 text-right tabular-nums">{formatRate(row.rate)}</td>
                            <td className="py-2 normal-case font-normal opacity-70">
                              {row.subtypes.map((s) => `${s.key.replace(/_/g, ' ')} ${s.count}`).join(' · ') || '—'}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
                {events?.error && (
                  <p className="mt-3 text-[10px] font-bold uppercase tracking-wider text-red-500">
                    Degraded: {events.error}
                  </p>
                )}
              </PanelCard>

              <PanelCard title="Incident Lifecycle" icon={<Activity size={14} />}>
                <div className="grid grid-cols-3 gap-4 mb-4 text-center">
                  <div className="border border-lcd-text/20 bg-black/10 p-3">
                    <div className="text-2xl font-black tabular-nums">{formatCount(lifecycle?.total)}</div>
                    <div className="text-[9px] font-bold uppercase tracking-widest opacity-50">Total</div>
                  </div>
                  <div className="border border-lcd-text/20 bg-black/10 p-3">
                    <div className="text-2xl font-black tabular-nums text-red-500">{formatCount(lifecycle?.open)}</div>
                    <div className="text-[9px] font-bold uppercase tracking-widest opacity-50">Open</div>
                  </div>
                  <div className="border border-lcd-text/20 bg-black/10 p-3">
                    <div className="text-2xl font-black tabular-nums text-emerald-500">{formatCount(lifecycle?.closed)}</div>
                    <div className="text-[9px] font-bold uppercase tracking-widest opacity-50">Closed</div>
                  </div>
                </div>
                <div className="text-[10px] font-bold uppercase tracking-widest opacity-60 mb-2">
                  Severity Mix
                </div>
                <BreakdownBars rows={lifecycleSeverities} emptyLabel="No incidents in window" accent="bg-yellow-500/80" />
                {lifecycle?.error && (
                  <p className="mt-3 text-[10px] font-bold uppercase tracking-wider text-red-500">
                    Degraded: {lifecycle.error}
                  </p>
                )}
              </PanelCard>
            </div>

            <div className="matrix-card p-4 text-[10px] font-bold uppercase tracking-wider opacity-50 space-y-1">
              <div className="flex flex-wrap gap-x-6 gap-y-1">
                <span>
                  VRU provenance: {vru?.provenance?.method ?? '—'}{' // '}{vru?.provenance?.confidence ?? 'no data'}
                </span>
                <span>Network provenance: {network?.provenance?.confidence ?? '—'}</span>
                <span>Feed split: {vruFeeds.map((r) => `${r.key} ${r.count}`).join(' · ') || '—'}</span>
                {updatedAt && <span>Last sync: {updatedAt}</span>}
              </div>
              <div>
                Exposure × conflict rates are pixel-space kinematics until feeds are homography-calibrated; corridor exposure is the network-level stand-in.
              </div>
            </div>
          </>
        )}
      </DashboardShell>
    </AuthGuard>
  );
}
