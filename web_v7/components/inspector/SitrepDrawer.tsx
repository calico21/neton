"use client";

import { Activity, AlertTriangle, Radio, Satellite, X } from "lucide-react";
import type { HazardRoiAlert, HazardsPayload, LiveLayersPayload, TlesPayload } from "@/lib/types";
import { formatMinutesCompact, type RoiPassPrediction } from "@/components/globe/orbital_math";

export interface SitrepDrawerProps {
  open: boolean;
  hazardAlerts: HazardRoiAlert[];
  hazards: HazardsPayload | null;
  layers: LiveLayersPayload | null;
  tles: TlesPayload | null;
  criticalPasses: Array<{
    roiId: string;
    roiName: string;
    s2: RoiPassPrediction | null;
    s1: RoiPassPrediction | null;
  }>;
  onJumpToRoi: (roiId: string) => void;
  onJumpToLatLon: (lat: number, lon: number, altMeters?: number) => void;
  onClose: () => void;
}

export function SitrepDrawer({
  open,
  hazardAlerts,
  hazards,
  layers,
  tles,
  criticalPasses,
  onJumpToRoi,
  onJumpToLatLon,
  onClose,
}: SitrepDrawerProps) {
  if (!open) return null;

  const firmsItems = layers?.layers?.firms?.items ?? [];
  const pwStatus = layers?.layers?.portwatch?.status ?? "OFFLINE_FALLBACK";
  const adsbStatus = layers?.layers?.adsb?.status ?? "OFFLINE_FALLBACK";

  return (
    <aside
      aria-label="Live Sitrep"
      className="neton-panel-contain absolute bottom-16 right-3 z-30 flex max-h-[min(420px,calc(100%-8rem))] w-[368px] max-w-[calc(100%-1.5rem)] flex-col rounded-[2px] border border-ruleCtrl bg-surface text-ink"
    >
      <header className="flex items-center justify-between border-b border-rule px-3.5 py-2.5">
        <div className="flex items-center gap-2">
          <Radio className="h-3.5 w-3.5 text-ok" strokeWidth={1.6} />
          <span className="text-[12px] font-medium text-ink">Live Sitrep</span>
          <span className="font-mono text-[11px] tabular-nums text-inkMuted">
            {hazardAlerts.length} proximity
          </span>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close Live Sitrep"
          className="rounded-[2px] border border-transparent p-0.5 text-inkMuted transition-colors hover:border-ruleCtrl hover:text-ink"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.5} />
        </button>
      </header>

      {/* Feed health pills */}
      <div className="flex flex-wrap items-center gap-1.5 border-b border-rule px-3.5 py-2 font-mono text-[11px] tabular-nums">
        <span
          className={`rounded-[2px] border px-1.5 py-0.5 ${
            hazards?.status === "OK" ? "border-ok/50 text-ok" : "border-warn/50 text-warn"
          }`}
        >
          USGS/EONET {hazards?.count ?? 0}
        </span>
        <span
          className={`rounded-[2px] border px-1.5 py-0.5 ${
            tles?.status === "OK" ? "border-ok/50 text-ok" : "border-warn/50 text-warn"
          }`}
        >
          SAT {tles?.satellites?.length ?? 0}
        </span>
        <span
          className={`rounded-[2px] border px-1.5 py-0.5 ${
            pwStatus === "OK" ? "border-ok/50 text-ok" : "border-rule text-inkMuted"
          }`}
        >
          PortWatch {pwStatus === "OK" ? "OK" : pwStatus.slice(0, 4)}
        </span>
        <span
          className={`rounded-[2px] border px-1.5 py-0.5 ${
            adsbStatus === "OK" ? "border-ok/50 text-ok" : "border-rule text-inkMuted"
          }`}
        >
          ADS-B {layers?.layers?.adsb?.item_count ?? 0}
        </span>
      </div>

      <div className="neton-scroller neton-scroll-shadows flex-1 divide-y divide-ruleSubtle overflow-y-auto">
        {/* Proximity Alerts (< 250 km) */}
        <section className="px-3.5 py-2.5">
          <div className="mb-1.5 flex items-center gap-1.5 font-mono text-[11px] uppercase tracking-wide text-crit">
            <AlertTriangle className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span>Hazard ↔ ROI Alerts (&lt;250 km)</span>
          </div>
          {hazardAlerts.length === 0 ? (
            <div className="text-[12px] text-inkSubtle">
              No M≥4.5 seismic or EONET events within 250 km of atlas sites.
            </div>
          ) : (
            <div className="space-y-1">
              {hazardAlerts.slice(0, 8).map((a) => (
                <button
                  key={a.alertId}
                  type="button"
                  onClick={() => onJumpToRoi(a.roi.roi_id)}
                  className="flex w-full items-start justify-between gap-2 rounded-[2px] border border-ruleSubtle bg-canvas px-2.5 py-1.5 text-left transition-colors hover:border-ruleCtrl hover:bg-elevated"
                >
                  <div className="min-w-0">
                    <div className="neton-truncate text-[12px] font-medium text-ink" title={a.roi.name}>
                      {a.roi.name}
                    </div>
                    <div className="neton-truncate font-mono text-[11px] text-inkSubtle" title={a.hazard.title}>
                      {a.hazard.title}
                    </div>
                  </div>
                  <span className="shrink-0 font-mono text-[11px] tabular-nums text-crit">
                    {Math.round(a.distanceKm)} km
                  </span>
                </button>
              ))}
            </div>
          )}
        </section>

        {/* Next EO Overpasses */}
        <section className="px-3.5 py-2.5">
          <div className="mb-1.5 flex items-center gap-1.5 font-mono text-[11px] uppercase tracking-wide text-accent">
            <Satellite className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span>Next S1/S2 Overpasses</span>
          </div>
          <div className="space-y-1">
            {criticalPasses.slice(0, 5).map((cp) => (
              <button
                key={cp.roiId}
                type="button"
                onClick={() => onJumpToRoi(cp.roiId)}
                className="flex w-full items-center justify-between gap-2 rounded-[2px] border border-ruleSubtle bg-canvas px-2.5 py-1.5 text-left transition-colors hover:border-ruleCtrl hover:bg-elevated"
              >
                <span className="neton-truncate text-[12px] text-ink" title={cp.roiName}>
                  {cp.roiName}
                </span>
                <span className="shrink-0 font-mono text-[11px] tabular-nums text-inkSecondary">
                  {cp.s2 ? `S2 ${formatMinutesCompact(cp.s2.inMinutes)}` : "S2 —"} ·{" "}
                  {cp.s1 ? `S1 ${formatMinutesCompact(cp.s1.inMinutes)}` : "S1 —"}
                </span>
              </button>
            ))}
          </div>
        </section>

        {/* Recent FIRMS / Notable Quakes */}
        <section className="px-3.5 py-2.5">
          <div className="mb-1.5 flex items-center gap-1.5 font-mono text-[11px] uppercase tracking-wide text-warn">
            <Activity className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span>Global Signals ({firmsItems.length} FIRMS)</span>
          </div>
          <div className="space-y-1">
            {(hazards?.events ?? [])
              .filter((e) => e.source === "usgs" && (e.magnitude ?? 0) >= 5.0)
              .slice(0, 4)
              .map((eq) => (
                <button
                  key={eq.event_id}
                  type="button"
                  onClick={() => onJumpToLatLon(eq.lat, eq.lon, 1_800_000)}
                  className="flex w-full items-center justify-between gap-2 rounded-[2px] border border-ruleSubtle bg-canvas px-2.5 py-1.5 text-left transition-colors hover:border-ruleCtrl hover:bg-elevated"
                >
                  <span className="neton-truncate text-[11px] text-inkSecondary" title={eq.title}>
                    {eq.title}
                  </span>
                  <span className="shrink-0 font-mono text-[11px] tabular-nums text-warn">
                    M{eq.magnitude?.toFixed(1)}
                  </span>
                </button>
              ))}
          </div>
        </section>
      </div>
    </aside>
  );
}
