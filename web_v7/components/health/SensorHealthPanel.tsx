"use client";

import { useMemo } from "react";
import {
  Activity,
  Database,
  Gauge,
  ShieldAlert,
} from "lucide-react";
import { formatUtcShort } from "@/lib/data_client";
import type {
  BundleManifest,
  FeedStatus,
  SensorHealthPayload,
  SurpriseEventsPayload,
} from "@/lib/types";

export interface SensorHealthPanelProps {
  health: SensorHealthPayload | null;
  surprise: SurpriseEventsPayload | null;
  manifest: BundleManifest | null;
}

const STATUS_BADGE: Record<FeedStatus, string> = {
  OK: "border-signalEmerald/50 bg-signalEmerald/10 text-signalEmerald",
  DEGRADED: "border-signalAmber/50 bg-signalAmber/10 text-signalAmber",
  AUTH_REQUIRED: "border-signalCrimson/50 bg-signalCrimson/10 text-signalCrimson",
  RATE_LIMITED: "border-signalAmber/50 bg-signalAmber/10 text-signalAmber",
  NO_RECENT_PASS: "border-hairline bg-panelAlt text-textMuted",
  INSUFFICIENT_PASSES: "border-signalAmber/50 bg-signalAmber/10 text-signalAmber",
  EXCLUDED_POLICY: "border-hairline bg-obsidian text-textMuted",
  OFFLINE_FALLBACK: "border-signalCyan/50 bg-signalCyan/10 text-signalCyan",
};

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function SensorHealthPanel({
  health,
  surprise,
  manifest,
}: SensorHealthPanelProps) {
  const summary = useMemo(() => {
    const sensors = health?.sensors ?? [];
    const okCount = sensors.filter((s) => s.status === "OK").length;
    const degradedCount = sensors.filter(
      (s) => s.status === "DEGRADED" || s.status === "RATE_LIMITED" || s.status === "OFFLINE_FALLBACK",
    ).length;
    const blockedCount = sensors.filter(
      (s) => s.status === "AUTH_REQUIRED" || s.status === "EXCLUDED_POLICY",
    ).length;
    const totalCloudFallbacks = sensors.reduce((acc, s) => acc + s.cloud_fallback_count, 0);
    return {
      total: sensors.length,
      okCount,
      degradedCount,
      blockedCount,
      totalCloudFallbacks,
    };
  }, [health]);

  const artifactEntries = useMemo(() => {
    if (!manifest) return [];
    return Object.entries(manifest.artifacts).sort(([a], [b]) => a.localeCompare(b));
  }, [manifest]);

  return (
    <div className="flex h-full w-full flex-col overflow-y-auto bg-obsidian p-4 text-[#E5EDF5]">
      <div className="mx-auto w-full max-w-6xl space-y-5">
        {/* Header & KPI Row */}
        <header className="flex flex-wrap items-start justify-between gap-3 border-b border-hairline pb-3">
          <div>
            <div className="flex items-center gap-2">
              <Activity className="h-4 w-4 text-signalCyan" />
              <h1 className="font-mono text-sm font-semibold uppercase tracking-wider text-white">
                Sensor Health & Pre-Overpass Scorecards
              </h1>
            </div>
            <p className="mt-1 font-mono text-[10px] text-textMuted">
              Bundle: {manifest?.bundle_id ?? "—"} · Backend: {manifest?.storage_backend ?? "—"} ·
              Generated {formatUtcShort(health?.generated_at_utc ?? manifest?.generated_at_utc)}
            </p>
          </div>
          {surprise && (
            <span
              className={`rounded border px-2 py-1 font-mono text-[10px] font-semibold ${STATUS_BADGE[surprise.model_status]}`}
            >
              MODEL: {surprise.model_status}
            </span>
          )}
        </header>

        {/* Summary KPIs */}
        <section className="grid grid-cols-2 gap-3 sm:grid-cols-5">
          <div className="rounded border border-hairline bg-panel p-3">
            <div className="text-[10px] uppercase tracking-wider text-textMuted">Feeds Tracked</div>
            <div className="mt-1 font-mono text-lg font-semibold text-white">{summary.total}</div>
          </div>
          <div className="rounded border border-hairline bg-panel p-3">
            <div className="text-[10px] uppercase tracking-wider text-textMuted">Healthy (OK)</div>
            <div className="mt-1 font-mono text-lg font-semibold text-signalEmerald">
              {summary.okCount}
            </div>
          </div>
          <div className="rounded border border-hairline bg-panel p-3">
            <div className="text-[10px] uppercase tracking-wider text-textMuted">Degraded / FB</div>
            <div className="mt-1 font-mono text-lg font-semibold text-signalAmber">
              {summary.degradedCount}
            </div>
          </div>
          <div className="rounded border border-hairline bg-panel p-3">
            <div className="text-[10px] uppercase tracking-wider text-textMuted">Cloud Fallbacks</div>
            <div className="mt-1 font-mono text-lg font-semibold text-signalCyan">
              {summary.totalCloudFallbacks}
            </div>
          </div>
          <div className="rounded border border-hairline bg-panel p-3">
            <div className="text-[10px] uppercase tracking-wider text-textMuted">Grounding Rej %</div>
            <div className="mt-1 font-mono text-lg font-semibold text-[#E5EDF5]">
              {surprise ? `${(surprise.grounding_rejection_rate * 100).toFixed(1)}%` : "—"}
            </div>
          </div>
        </section>

        {/* Sensor Feed Health Table */}
        <section>
          <div className="mb-2 flex items-center gap-1.5 font-mono text-xs font-semibold uppercase tracking-wider text-[#CBD5E1]">
            <ShieldAlert className="h-3.5 w-3.5 text-signalCyan" />
            <span>Ingestion Feeds</span>
          </div>

          {!health || health.sensors.length === 0 ? (
            <div className="rounded border border-dashed border-hairline bg-panel p-6 text-center font-mono text-xs text-textMuted">
              NO_SENSOR_HEALTH_SNAPSHOT — sensor_health.json unavailable.
            </div>
          ) : (
            <div className="overflow-x-auto rounded border border-hairline bg-panel">
              <table className="w-full border-collapse text-left font-mono text-[11px]">
                <thead className="border-b border-hairline bg-obsidian/80 text-[10px] uppercase tracking-wider text-textMuted">
                  <tr>
                    <th className="px-3 py-2">Feed</th>
                    <th className="px-3 py-2">Status</th>
                    <th className="px-3 py-2">Last T_k (UTC)</th>
                    <th className="px-3 py-2 text-right">Age (h)</th>
                    <th className="px-3 py-2 text-right">HTTP</th>
                    <th className="px-3 py-2 text-right">Latency</th>
                    <th className="px-3 py-2 text-right">Cloud FB</th>
                    <th className="px-3 py-2 text-right">Gnd Rej</th>
                    <th className="px-3 py-2">Cadence / Detail</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-hairline/70">
                  {health.sensors.map((s) => (
                    <tr key={s.feed_id} className="hover:bg-panelAlt/40">
                      <td className="px-3 py-2">
                        <div className="font-semibold text-white">{s.feed_id}</div>
                        <div className="text-[9px] text-textMuted">{s.category}</div>
                      </td>
                      <td className="whitespace-nowrap px-3 py-2">
                        <span
                          className={`rounded border px-1.5 py-0.5 text-[9px] font-semibold ${STATUS_BADGE[s.status]}`}
                        >
                          {s.status}
                        </span>
                      </td>
                      <td className="whitespace-nowrap px-3 py-2 text-[10px] text-[#CBD5E1]">
                        {formatUtcShort(s.last_t_k_utc)}
                      </td>
                      <td className="whitespace-nowrap px-3 py-2 text-right text-[#CBD5E1]">
                        {s.age_hours !== null ? s.age_hours.toFixed(1) : "—"}
                      </td>
                      <td
                        className={`whitespace-nowrap px-3 py-2 text-right ${
                          s.http_status === null
                            ? "text-textMuted"
                            : s.http_status >= 200 && s.http_status < 300
                              ? "text-signalEmerald"
                              : s.http_status >= 400
                                ? "text-signalCrimson"
                                : "text-signalAmber"
                        }`}
                      >
                        {s.http_status ?? "—"}
                      </td>
                      <td className="whitespace-nowrap px-3 py-2 text-right text-[#CBD5E1]">
                        {s.latency_ms !== null ? `${Math.round(s.latency_ms)} ms` : "—"}
                      </td>
                      <td
                        className={`whitespace-nowrap px-3 py-2 text-right ${
                          s.cloud_fallback_count > 0 ? "text-signalAmber" : "text-textMuted"
                        }`}
                      >
                        {s.cloud_fallback_count}
                      </td>
                      <td className="whitespace-nowrap px-3 py-2 text-right text-[#CBD5E1]">
                        {s.grounding_rejection_rate !== null
                          ? `${(s.grounding_rejection_rate * 100).toFixed(1)}%`
                          : "—"}
                      </td>
                      <td className="max-w-[260px] px-3 py-2 text-[10px] text-textMuted">
                        <div className="truncate text-[#94A3B8]">{s.cadence_note}</div>
                        {s.detail && <div className="truncate">{s.detail}</div>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        {/* Honest Pre-Overpass Scorecards */}
        <section>
          <div className="mb-2 flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 font-mono text-xs font-semibold uppercase tracking-wider text-[#CBD5E1]">
              <Gauge className="h-3.5 w-3.5 text-signalCyan" />
              <span>Pre-Overpass Forecast Scorecards</span>
            </div>
            <span className="font-mono text-[10px] text-textMuted">
              Nominal ACI Coverage:{" "}
              {surprise ? surprise.nominal_aci_coverage.toFixed(2) : "0.80"}
            </span>
          </div>

          {!surprise || surprise.scorecards.length === 0 ? (
            <div className="rounded border border-dashed border-hairline bg-panel p-6 text-center font-mono text-xs text-textMuted">
              INSUFFICIENT_PASSES — no pre-overpass scorecards recorded yet.
            </div>
          ) : (
            <div className="overflow-x-auto rounded border border-hairline bg-panel">
              <table className="w-full border-collapse text-left font-mono text-[11px]">
                <thead className="border-b border-hairline bg-obsidian/80 text-[10px] uppercase tracking-wider text-textMuted">
                  <tr>
                    <th className="px-3 py-2">Channel</th>
                    <th className="px-3 py-2 text-right">n_passes</th>
                    <th className="px-3 py-2">Status</th>
                    <th className="px-3 py-2 text-right">RMSE Model</th>
                    <th className="px-3 py-2 text-right">RMSE Persist</th>
                    <th className="px-3 py-2 text-right">ΔRMSE %</th>
                    <th className="px-3 py-2 text-right">ACI Cov (vs 0.80)</th>
                    <th className="px-3 py-2">Model / Note</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-hairline/70">
                  {surprise.scorecards.map((sc) => {
                    const insufficient =
                      sc.status === "INSUFFICIENT_PASSES" || sc.n_passes < 5;
                    return (
                      <tr key={sc.channel} className="hover:bg-panelAlt/40">
                        <td className="px-3 py-2 font-semibold text-white">{sc.channel}</td>
                        <td className="px-3 py-2 text-right text-[#E5EDF5]">{sc.n_passes}</td>
                        <td className="whitespace-nowrap px-3 py-2">
                          <span
                            className={`rounded border px-1.5 py-0.5 text-[9px] font-semibold ${
                              insufficient
                                ? "border-signalAmber/50 bg-signalAmber/10 text-signalAmber"
                                : "border-signalEmerald/50 bg-signalEmerald/10 text-signalEmerald"
                            }`}
                          >
                            {insufficient ? "INSUFFICIENT_PASSES" : sc.status}
                          </span>
                        </td>
                        <td className="px-3 py-2 text-right text-[#CBD5E1]">
                          {sc.rmse_model !== null ? sc.rmse_model.toFixed(4) : "—"}
                        </td>
                        <td className="px-3 py-2 text-right text-[#CBD5E1]">
                          {sc.rmse_persistence !== null ? sc.rmse_persistence.toFixed(4) : "—"}
                        </td>
                        <td
                          className={`px-3 py-2 text-right font-semibold ${
                            sc.delta_rmse_pct === null
                              ? "text-textMuted"
                              : sc.delta_rmse_pct < 0
                                ? "text-signalEmerald"
                                : "text-signalCrimson"
                          }`}
                        >
                          {sc.delta_rmse_pct !== null
                            ? `${sc.delta_rmse_pct >= 0 ? "+" : ""}${sc.delta_rmse_pct.toFixed(1)}%`
                            : "—"}
                        </td>
                        <td className="px-3 py-2 text-right text-[#CBD5E1]">
                          {sc.aci_coverage !== null ? (
                            <span>
                              {sc.aci_coverage.toFixed(2)}{" "}
                              <span className="text-[9px] text-textMuted">
                                / {sc.nominal_coverage.toFixed(2)}
                              </span>
                            </span>
                          ) : (
                            "—"
                          )}
                        </td>
                        <td className="max-w-[240px] px-3 py-2 text-[10px] text-textMuted">
                          <div className="truncate text-[#94A3B8]">{sc.model_family}</div>
                          {sc.note && <div className="truncate">{sc.note}</div>}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>

        {/* Bundle Artifact Provenance */}
        {artifactEntries.length > 0 && (
          <section>
            <div className="mb-2 flex items-center gap-1.5 font-mono text-xs font-semibold uppercase tracking-wider text-[#CBD5E1]">
              <Database className="h-3.5 w-3.5 text-signalCyan" />
              <span>Bundle Artifact Manifest ({artifactEntries.length})</span>
            </div>
            <div className="overflow-x-auto rounded border border-hairline bg-panel">
              <table className="w-full border-collapse text-left font-mono text-[10px]">
                <thead className="border-b border-hairline bg-obsidian/80 text-[9px] uppercase tracking-wider text-textMuted">
                  <tr>
                    <th className="px-3 py-1.5">Artifact</th>
                    <th className="px-3 py-1.5">SHA-256</th>
                    <th className="px-3 py-1.5 text-right">Size</th>
                    <th className="px-3 py-1.5">Updated (UTC)</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-hairline/60">
                  {artifactEntries.map(([name, entry]) => (
                    <tr key={name} className="hover:bg-panelAlt/30">
                      <td className="px-3 py-1.5 text-white">{entry.path || name}</td>
                      <td className="px-3 py-1.5 text-textMuted" title={entry.sha256}>
                        {entry.sha256.slice(0, 16)}…
                      </td>
                      <td className="px-3 py-1.5 text-right text-[#CBD5E1]">
                        {formatBytes(entry.bytes)}
                      </td>
                      <td className="px-3 py-1.5 text-textMuted">
                        {formatUtcShort(entry.updated_at_utc)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        )}
      </div>
    </div>
  );
}
