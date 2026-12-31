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
  criticalPasses: Array<{ roiId: string; roiName: string; s2: RoiPassPrediction | null; s1: RoiPassPrediction | null }>;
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
    <aside className="absolute bottom-12 right-3 z-30 flex max-h-[420px] w-[360px] flex-col border border-rule bg-surface/95 text-ink backdrop-blur-sm">
      <header className="flex items-center justify-between border-b border-rule px-3.5 py-2">
        <div className="flex items-center gap-2">
          <Radio className="h-3.5 w-3.5 text-ok" strokeWidth={1.6} />
          <span className="text-[12px] font-medium">Live Sitrep</span>
          <span className="font-mono text-[10px] text-inkDim">
            {hazardAlerts.length} proximity
          </span>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close Live Sitrep"
          className="text-inkDim hover:text-ink"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.5} />
        </button>
      </header>

      {/* Feed health pills */}
      <div className="flex flex-wrap items-center gap-1.5 border-b border-rule px-3.5 py-2 font-mono text-[9.5px]">
        <span className={`border px-1.5 py-0.5 ${hazards?.status === "OK" ? "border-ok/40 text-ok" : "border-warn/40 text-warn"}`}>
          USGS/EONET {hazards?.count ?? 0}
        </span>
        <span className={`border px-1.5 py-0.5 ${tles?.status === "OK" ? "border-ok/40 text-ok" : "border-warn/40 text-warn"}`}>
          SAT {tles?.satellites?.length ?? 0}
        </span>
        <span className={`border px-1.5 py-0.5 ${pwStatus === "OK" ? "border-ok/40 text-ok" : "border-rule text-inkDim"}`}>
          PortWatch {pwStatus === "OK" ? "OK" : pwStatus.slice(0, 4)}
        </span>
        <span className={`border px-1.5 py-0.5 ${adsbStatus === "OK" ? "border-ok/40 text-ok" : "border-rule text-inkDim"}`}>
          ADS-B {layers?.layers?.adsb?.item_count ?? 0}
        </span>
      </div>

      <div className="flex-1 overflow-y-auto divide-y divide-ruleSubtle">
        {/* Proximity Alerts (< 250 km) */}
        <section className="px-3.5 py-2.5">
          <div className="mb-1.5 flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-crit">
            <AlertTriangle className="h-3 w-3" strokeWidth={1.6} />
            <span>Hazard ↔ ROI Alerts (&lt;250 km)</span>
          </div>
          {hazardAlerts.length === 0 ? (
            <div className="text-[11px] text-inkDim">
              No M≥4.5 seismic or EONET events within 250 km of atlas sites.
            </div>
          ) : (
            <div className="space-y-1">
              {hazardAlerts.slice(0, 8).map((a) => (
                <button
                  key={a.alertId}
                  type="button"
                  onClick={() => onJumpToRoi(a.roi.roi_id)}
                  className="flex w-full items-start justify-between gap-2 bg-canvas px-2 py-1.5 text-left hover:bg-elevated"
                >
                  <div className="min-w-0">
                    <div className="truncate text-[11px] font-medium text-ink">
                      {a.roi.name}
                    </div>
                    <div className="truncate font-mono text-[9.5px] text-inkDim">
                      {a.hazard.title}
                    </div>
                  </div>
                  <span className="shrink-0 font-mono text-[10px] text-crit tabular-nums">
                    {Math.round(a.distanceKm)} km
                  </span>
                </button>
              ))}
            </div>
          )}
        </section>

        {/* Next EO Overpasses */}
        <section className="px-3.5 py-2.5">
          <div className="mb-1.5 flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-accent">
            <Satellite className="h-3 w-3" strokeWidth={1.6} />
            <span>Next S1/S2 Overpasses</span>
          </div>
          <div className="space-y-1">
            {criticalPasses.slice(0, 5).map((cp) => (
              <button
                key={cp.roiId}
                type="button"
                onClick={() => onJumpToRoi(cp.roiId)}
                className="flex w-full items-center justify-between gap-2 bg-canvas px-2 py-1 text-left hover:bg-elevated"
              >
                <span className="truncate text-[11px] text-ink">{cp.roiName}</span>
                <span className="shrink-0 font-mono text-[9.5px] tabular-nums text-inkMuted">
                  {cp.s2 ? `S2 ${formatMinutesCompact(cp.s2.inMinutes)}` : "S2 —"} ·{" "}
                  {cp.s1 ? `S1 ${formatMinutesCompact(cp.s1.inMinutes)}` : "S1 —"}
                </span>
              </button>
            ))}
          </div>
        </section>

        {/* Recent FIRMS / Notable Quakes */}
        <section className="px-3.5 py-2.5">
          <div className="mb-1.5 flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-warn">
            <Activity className="h-3 w-3" strokeWidth={1.6} />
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
                  className="flex w-full items-center justify-between gap-2 bg-canvas px-2 py-1 text-left hover:bg-elevated"
                >
                  <span className="truncate text-[10.5px] text-inkMuted">{eq.title}</span>
                  <span className="shrink-0 font-mono text-[9.5px] text-warn tabular-nums">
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
