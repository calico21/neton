"use client";

import { useMemo } from "react";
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

const STATUS_COLOR: Record<FeedStatus, string> = {
  OK: "text-ok",
  DEGRADED: "text-warn",
  AUTH_REQUIRED: "text-crit",
  RATE_LIMITED: "text-warn",
  NO_RECENT_PASS: "text-inkDim",
  INSUFFICIENT_PASSES: "text-warn",
  EXCLUDED_POLICY: "text-inkDim",
  OFFLINE_FALLBACK: "text-accent",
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
    const totalCloudFallbacks = sensors.reduce((acc, s) => acc + s.cloud_fallback_count, 0);
    return {
      total: sensors.length,
      okCount,
      degradedCount,
      totalCloudFallbacks,
    };
  }, [health]);

  const artifactEntries = useMemo(() => {
    if (!manifest) return [];
    return Object.entries(manifest.artifacts).sort(([a], [b]) => a.localeCompare(b));
  }, [manifest]);

  return (
    <div className="flex h-full w-full flex-col overflow-y-auto bg-canvas px-6 py-6 text-ink">
      <div className="mx-auto w-full max-w-6xl space-y-8">
        {/* Header */}
        <header className="flex flex-wrap items-end justify-between gap-4 border-b border-rule pb-4">
          <div>
            <h1 className="text-[20px] font-medium tracking-[-0.015em] text-ink">
              Sensor health & scorecards
            </h1>
            <p className="mt-1 font-mono text-[11px] tabular-nums text-inkMuted">
              Bundle {manifest?.bundle_id ?? "—"} · {manifest?.storage_backend ?? "—"} ·{" "}
              {formatUtcShort(health?.generated_at_utc ?? manifest?.generated_at_utc)}
            </p>
          </div>
          {surprise && (
            <span className={`font-mono text-[11px] ${STATUS_COLOR[surprise.model_status]}`}>
              Model: {surprise.model_status}
            </span>
          )}
        </header>

        {/* Flat Metric Strip (separated by vertical rules, zero cards) */}
        <section className="grid grid-cols-2 divide-y divide-rule border-b border-rule pb-6 sm:grid-cols-5 sm:divide-x sm:divide-y-0">
          <div className="py-2 sm:px-5 sm:first:pl-0">
            <div className="text-[11px] text-inkDim">Feeds tracked</div>
            <div className="mt-1 font-mono text-[22px] font-medium tabular-nums text-ink">
              {summary.total}
            </div>
          </div>
          <div className="py-2 sm:px-5">
            <div className="text-[11px] text-inkDim">Healthy</div>
            <div className="mt-1 font-mono text-[22px] font-medium tabular-nums text-ok">
              {summary.okCount}
            </div>
          </div>
          <div className="py-2 sm:px-5">
            <div className="text-[11px] text-inkDim">Degraded / fallback</div>
            <div className="mt-1 font-mono text-[22px] font-medium tabular-nums text-warn">
              {summary.degradedCount}
            </div>
          </div>
          <div className="py-2 sm:px-5">
            <div className="text-[11px] text-inkDim">Cloud fallbacks</div>
            <div className="mt-1 font-mono text-[22px] font-medium tabular-nums text-ink">
              {summary.totalCloudFallbacks}
            </div>
          </div>
          <div className="py-2 sm:px-5">
            <div className="text-[11px] text-inkDim">Grounding rejection</div>
            <div className="mt-1 font-mono text-[22px] font-medium tabular-nums text-ink">
              {surprise ? `${(surprise.grounding_rejection_rate * 100).toFixed(1)}%` : "—"}
            </div>
          </div>
        </section>

        {/* Ingestion Feeds Table */}
        <section>
          <h2 className="mb-3 text-[13px] font-medium text-ink">Ingestion feeds</h2>

          {!health || health.sensors.length === 0 ? (
            <p className="border-t border-rule py-6 text-[12px] text-inkDim">
              sensor_health.json unavailable in active bundle.
            </p>
          ) : (
            <div className="overflow-x-auto border-t border-rule">
              <table className="w-full border-collapse text-left">
                <thead>
                  <tr className="border-b border-rule text-[11px] text-inkDim">
                    <th className="py-2 pr-3 font-normal">Feed</th>
                    <th className="py-2 px-3 font-normal">Status</th>
                    <th className="py-2 px-3 font-normal">Last T_k (UTC)</th>
                    <th className="py-2 px-3 text-right font-normal">Age (h)</th>
                    <th className="py-2 px-3 text-right font-normal">HTTP</th>
                    <th className="py-2 px-3 text-right font-normal">Latency</th>
                    <th className="py-2 px-3 text-right font-normal">Cloud fb</th>
                    <th className="py-2 px-3 text-right font-normal">Gnd rej</th>
                    <th className="py-2 pl-3 font-normal">Cadence / detail</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-ruleSubtle">
                  {health.sensors.map((s) => (
                    <tr key={s.feed_id} className="hover:bg-elevated/40">
                      <td className="py-2.5 pr-3">
                        <div className="text-[12px] font-medium text-ink">{s.feed_id}</div>
                        <div className="text-[10px] text-inkDim">{s.category}</div>
                      </td>
                      <td className={`whitespace-nowrap py-2.5 px-3 font-mono text-[11px] ${STATUS_COLOR[s.status]}`}>
                        {s.status}
                      </td>
                      <td className="whitespace-nowrap py-2.5 px-3 font-mono text-[11px] tabular-nums text-inkMuted">
                        {formatUtcShort(s.last_t_k_utc)}
                      </td>
                      <td className="whitespace-nowrap py-2.5 px-3 text-right font-mono text-[11px] tabular-nums text-inkMuted">
                        {s.age_hours !== null ? s.age_hours.toFixed(1) : "—"}
                      </td>
                      <td
                        className={`whitespace-nowrap py-2.5 px-3 text-right font-mono text-[11px] tabular-nums ${
                          s.http_status === null
                            ? "text-inkDim"
                            : s.http_status >= 200 && s.http_status < 300
                              ? "text-ok"
                              : s.http_status >= 400
                                ? "text-crit"
                                : "text-warn"
                        }`}
                      >
                        {s.http_status ?? "—"}
                      </td>
                      <td className="whitespace-nowrap py-2.5 px-3 text-right font-mono text-[11px] tabular-nums text-inkMuted">
                        {s.latency_ms !== null ? `${Math.round(s.latency_ms)} ms` : "—"}
                      </td>
                      <td
                        className={`whitespace-nowrap py-2.5 px-3 text-right font-mono text-[11px] tabular-nums ${
                          s.cloud_fallback_count > 0 ? "text-warn" : "text-inkDim"
                        }`}
                      >
                        {s.cloud_fallback_count}
                      </td>
                      <td className="whitespace-nowrap py-2.5 px-3 text-right font-mono text-[11px] tabular-nums text-inkMuted">
                        {s.grounding_rejection_rate !== null
                          ? `${(s.grounding_rejection_rate * 100).toFixed(1)}%`
                          : "—"}
                      </td>
                      <td className="max-w-[260px] py-2.5 pl-3 text-[11px] text-inkMuted">
                        <div className="truncate">{s.cadence_note}</div>
                        {s.detail && <div className="truncate text-[10px] text-inkDim">{s.detail}</div>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        {/* Pre-Overpass Scorecards */}
        <section>
          <div className="mb-3 flex items-baseline justify-between gap-2">
            <h2 className="text-[13px] font-medium text-ink">Pre-overpass forecast scorecards</h2>
            <span className="font-mono text-[11px] tabular-nums text-inkDim">
              Nominal ACI coverage {surprise ? surprise.nominal_aci_coverage.toFixed(2) : "0.80"}
            </span>
          </div>

          {!surprise || surprise.scorecards.length === 0 ? (
            <p className="border-t border-rule py-6 text-[12px] text-inkDim">
              Insufficient passes — no pre-overpass scorecards recorded yet.
            </p>
          ) : (
            <div className="overflow-x-auto border-t border-rule">
              <table className="w-full border-collapse text-left">
                <thead>
                  <tr className="border-b border-rule text-[11px] text-inkDim">
                    <th className="py-2 pr-3 font-normal">Channel</th>
                    <th className="py-2 px-3 text-right font-normal">Passes</th>
                    <th className="py-2 px-3 font-normal">Status</th>
                    <th className="py-2 px-3 text-right font-normal">RMSE model</th>
                    <th className="py-2 px-3 text-right font-normal">RMSE persist</th>
                    <th className="py-2 px-3 text-right font-normal">ΔRMSE %</th>
                    <th className="py-2 px-3 text-right font-normal">ACI cov</th>
                    <th className="py-2 pl-3 font-normal">Model / note</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-ruleSubtle">
                  {surprise.scorecards.map((sc) => {
                    const insufficient = sc.status === "INSUFFICIENT_PASSES" || sc.n_passes < 5;
                    return (
                      <tr key={sc.channel} className="hover:bg-elevated/40">
                        <td className="py-2.5 pr-3 text-[12px] font-medium text-ink">
                          {sc.channel}
                        </td>
                        <td className="py-2.5 px-3 text-right font-mono text-[11px] tabular-nums text-ink">
                          {sc.n_passes}
                        </td>
                        <td
                          className={`whitespace-nowrap py-2.5 px-3 font-mono text-[10px] ${
                            insufficient ? "text-warn" : "text-ok"
                          }`}
                        >
                          {insufficient ? "INSUFFICIENT_PASSES" : sc.status}
                        </td>
                        <td className="py-2.5 px-3 text-right font-mono text-[11px] tabular-nums text-inkMuted">
                          {sc.rmse_model !== null ? sc.rmse_model.toFixed(4) : "—"}
                        </td>
                        <td className="py-2.5 px-3 text-right font-mono text-[11px] tabular-nums text-inkMuted">
                          {sc.rmse_persistence !== null ? sc.rmse_persistence.toFixed(4) : "—"}
                        </td>
                        <td
                          className={`py-2.5 px-3 text-right font-mono text-[11px] tabular-nums ${
                            sc.delta_rmse_pct === null
                              ? "text-inkDim"
                              : sc.delta_rmse_pct < 0
                                ? "text-ok"
                                : "text-crit"
                          }`}
                        >
                          {sc.delta_rmse_pct !== null
                            ? `${sc.delta_rmse_pct >= 0 ? "+" : ""}${sc.delta_rmse_pct.toFixed(1)}%`
                            : "—"}
                        </td>
                        <td className="py-2.5 px-3 text-right font-mono text-[11px] tabular-nums text-inkMuted">
                          {sc.aci_coverage !== null
                            ? `${sc.aci_coverage.toFixed(2)} / ${sc.nominal_coverage.toFixed(2)}`
                            : "—"}
                        </td>
                        <td className="max-w-[240px] py-2.5 pl-3 text-[11px] text-inkMuted">
                          <div className="truncate">{sc.model_family}</div>
                          {sc.note && <div className="truncate text-[10px] text-inkDim">{sc.note}</div>}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>

        {/* Artifact Manifest */}
        {artifactEntries.length > 0 && (
          <section>
            <h2 className="mb-3 text-[13px] font-medium text-ink">
              Bundle artifact manifest ({artifactEntries.length})
            </h2>
            <div className="overflow-x-auto border-t border-rule">
              <table className="w-full border-collapse text-left">
                <thead>
                  <tr className="border-b border-rule text-[11px] text-inkDim">
                    <th className="py-2 pr-3 font-normal">Artifact</th>
                    <th className="py-2 px-3 font-normal">SHA-256</th>
                    <th className="py-2 px-3 text-right font-normal">Size</th>
                    <th className="py-2 pl-3 font-normal">Updated (UTC)</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-ruleSubtle font-mono text-[11px] tabular-nums">
                  {artifactEntries.map(([name, entry]) => (
                    <tr key={name} className="hover:bg-elevated/40">
                      <td className="py-2 pr-3 text-ink">{entry.path || name}</td>
                      <td className="py-2 px-3 text-inkDim" title={entry.sha256}>
                        {entry.sha256.slice(0, 16)}…
                      </td>
                      <td className="py-2 px-3 text-right text-inkMuted">
                        {formatBytes(entry.bytes)}
                      </td>
                      <td className="py-2 pl-3 text-inkDim">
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
