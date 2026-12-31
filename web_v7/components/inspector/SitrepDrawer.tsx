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
      className="neton-glass-popover fixed left-[64px] top-1/2 z-30 flex max-h-[min(540px,calc(100vh-160px))] w-[328px] max-w-[calc(100vw-80px)] -translate-y-1/2 flex-col overflow-hidden rounded-[16px] text-[#F2F4F7] lg:left-[84px]"
    >
      <header className="flex items-center justify-between border-b border-[rgba(255,255,255,0.08)] px-4 py-3">
        <div className="flex items-center gap-2">
          <Radio className="h-3.5 w-3.5 text-[#4CC38A]" strokeWidth={1.6} />
          <span className="text-[12.5px] font-semibold text-[#F2F4F7]">Sitrep &amp; Sensor Health</span>
          <span className="text-[10.5px] tabular-nums text-[#8E949E]">
            {hazardAlerts.length} alerts
          </span>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close Live Sitrep"
          className="flex h-6 w-6 items-center justify-center rounded-full text-[#8E949E] transition-colors hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.6} />
        </button>
      </header>

      {/* Feed health pills */}
      <div className="flex flex-wrap items-center gap-1.5 border-b border-[rgba(255,255,255,0.08)] px-4 py-2.5 text-[10.5px] tabular-nums">
        <span
          className={`rounded-full border px-2 py-0.5 ${
            hazards?.status === "OK"
              ? "border-[rgba(76,195,138,0.40)] text-[#4CC38A]"
              : "border-[rgba(217,168,91,0.40)] text-[#D9A85B]"
          }`}
        >
          USGS/EONET {hazards?.count ?? 0}
        </span>
        <span
          className={`rounded-full border px-2 py-0.5 ${
            tles?.status === "OK"
              ? "border-[rgba(76,195,138,0.40)] text-[#4CC38A]"
              : "border-[rgba(217,168,91,0.40)] text-[#D9A85B]"
          }`}
        >
          SAT {tles?.satellites?.length ?? 0}
        </span>
        <span
          className={`rounded-full border px-2 py-0.5 ${
            pwStatus === "OK"
              ? "border-[rgba(76,195,138,0.40)] text-[#4CC38A]"
              : "border-[rgba(255,255,255,0.10)] text-[#8E949E]"
          }`}
        >
          PortWatch {pwStatus === "OK" ? "OK" : pwStatus.slice(0, 4)}
        </span>
        <span
          className={`rounded-full border px-2 py-0.5 ${
            adsbStatus === "OK"
              ? "border-[rgba(76,195,138,0.40)] text-[#4CC38A]"
              : "border-[rgba(255,255,255,0.10)] text-[#8E949E]"
          }`}
        >
          ADS-B {layers?.layers?.adsb?.item_count ?? 0}
        </span>
      </div>

      <div className="neton-scroller flex-1 divide-y divide-[rgba(255,255,255,0.08)] overflow-y-auto">
        {/* Proximity Alerts (< 250 km) */}
        <section className="px-4 py-3">
          <div className="mb-2 flex items-center gap-1.5 text-[10.5px] font-medium uppercase tracking-wider text-[#D66862]">
            <AlertTriangle className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span>Hazard ↔ ROI Alerts (&lt;250 km)</span>
          </div>
          {hazardAlerts.length === 0 ? (
            <div className="text-[11.5px] text-[#5F6670]">
              No M≥4.5 seismic or EONET events within 250 km of atlas sites.
            </div>
          ) : (
            <div className="space-y-1.5">
              {hazardAlerts.slice(0, 8).map((a) => (
                <button
                  key={a.alertId}
                  type="button"
                  onClick={() => onJumpToRoi(a.roi.roi_id)}
                  className="flex w-full items-start justify-between gap-2 rounded-[8px] border border-[rgba(255,255,255,0.07)] bg-[rgba(255,255,255,0.025)] px-2.5 py-2 text-left transition-colors hover:border-[rgba(255,255,255,0.16)] hover:bg-[rgba(255,255,255,0.05)]"
                >
                  <div className="min-w-0">
                    <div className="neton-truncate text-[12px] font-medium text-[#F2F4F7]" title={a.roi.name}>
                      {a.roi.name}
                    </div>
                    <div className="neton-truncate text-[10.5px] text-[#8E949E]" title={a.hazard.title}>
                      {a.hazard.title}
                    </div>
                  </div>
                  <span className="shrink-0 text-[11px] font-medium tabular-nums text-[#D66862]">
                    {Math.round(a.distanceKm)} km
                  </span>
                </button>
              ))}
            </div>
          )}
        </section>

        {/* Next EO Overpasses */}
        <section className="px-4 py-3">
          <div className="mb-2 flex items-center gap-1.5 text-[10.5px] font-medium uppercase tracking-wider text-[#8E949E]">
            <Satellite className="h-3.5 w-3.5 text-[#F2F4F7]" strokeWidth={1.6} />
            <span>Next S1 / S2 Overpasses</span>
          </div>
          <div className="space-y-1.5">
            {criticalPasses.slice(0, 5).map((cp) => (
              <button
                key={cp.roiId}
                type="button"
                onClick={() => onJumpToRoi(cp.roiId)}
                className="flex w-full items-center justify-between gap-2 rounded-[8px] border border-[rgba(255,255,255,0.07)] bg-[rgba(255,255,255,0.025)] px-2.5 py-2 text-left transition-colors hover:border-[rgba(255,255,255,0.16)] hover:bg-[rgba(255,255,255,0.05)]"
              >
                <span className="neton-truncate text-[12px] text-[#F2F4F7]" title={cp.roiName}>
                  {cp.roiName}
                </span>
                <span className="shrink-0 text-[10.5px] tabular-nums text-[#8E949E]">
                  {cp.s2 ? `S2 ${formatMinutesCompact(cp.s2.inMinutes)}` : "S2 —"} •{" "}
                  {cp.s1 ? `S1 ${formatMinutesCompact(cp.s1.inMinutes)}` : "S1 —"}
                </span>
              </button>
            ))}
          </div>
        </section>

        {/* Recent FIRMS / Notable Quakes */}
        <section className="px-4 py-3">
          <div className="mb-2 flex items-center gap-1.5 text-[10.5px] font-medium uppercase tracking-wider text-[#D9A85B]">
            <Activity className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span>Global Signals ({firmsItems.length} FIRMS)</span>
          </div>
          <div className="space-y-1.5">
            {(hazards?.events ?? [])
              .filter((e) => e.source === "usgs" && (e.magnitude ?? 0) >= 5.0)
              .slice(0, 4)
              .map((eq) => (
                <button
                  key={eq.event_id}
                  type="button"
                  onClick={() => onJumpToLatLon(eq.lat, eq.lon, 1_800_000)}
                  className="flex w-full items-center justify-between gap-2 rounded-[8px] border border-[rgba(255,255,255,0.07)] bg-[rgba(255,255,255,0.025)] px-2.5 py-2 text-left transition-colors hover:border-[rgba(255,255,255,0.16)] hover:bg-[rgba(255,255,255,0.05)]"
                >
                  <span className="neton-truncate text-[11px] text-[#8E949E]" title={eq.title}>
                    {eq.title}
                  </span>
                  <span className="shrink-0 text-[11px] font-medium tabular-nums text-[#D9A85B]">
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
