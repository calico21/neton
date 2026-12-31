"use client";

/* eslint-disable @next/next/no-img-element */

import { useEffect, useMemo, useState } from "react";
import { Check, Copy, Crosshair, ExternalLink, X } from "lucide-react";
import { formatUtcShort, resolveArtifactUrl } from "@/lib/data_client";
import type { AtlasRoi, ChipArtifact, OverpassEvent, TleRecord } from "@/lib/types";
import {
  compileSatRecs,
  computeSatelliteTelemetry,
  computeUpcomingRoisForSatellite,
  formatMinutesCompact,
} from "@/components/globe/orbital_math";

export interface SatellitePanelProps {
  satellite: TleRecord;
  passes: OverpassEvent[];
  chips: ChipArtifact[];
  atlasRois?: AtlasRoi[];
  tracking?: boolean;
  onToggleTrack?: () => void;
  onSelectRoi: (roiId: string) => void;
  onClose: () => void;
}

function formatCountdown(targetIso: string, nowMs: number): string {
  const targetMs = new Date(targetIso).getTime();
  if (Number.isNaN(targetMs)) return "—";
  const diffS = Math.round((targetMs - nowMs) / 1000);
  if (diffS <= 0) return diffS > -300 ? "In pass" : "Past";
  const h = Math.floor(diffS / 3600);
  const m = Math.floor((diffS % 3600) / 60);
  const s = diffS % 60;
  if (h >= 24) {
    const d = Math.floor(h / 24);
    return `T−${d}d ${String(h % 24).padStart(2, "0")}h`;
  }
  return `T−${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function pickChipThumbnail(chip: ChipArtifact): string | null {
  const priority = ["rgb", "sar_vv", "swir", "diff"];
  for (const band of priority) {
    const p = chip.overlay_paths[band];
    if (p) return p;
  }
  const firstKey = Object.keys(chip.overlay_paths)[0];
  return firstKey ? chip.overlay_paths[firstKey] : null;
}

export function SatellitePanel({
  satellite,
  passes,
  chips,
  atlasRois = [],
  tracking = false,
  onToggleTrack,
  onSelectRoi,
  onClose,
}: SatellitePanelProps) {
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const [copiedSha, setCopiedSha] = useState(false);

  const satEntry = useMemo(() => compileSatRecs([satellite])[0] ?? null, [satellite]);
  const telemetry = useMemo(
    () => (satEntry ? computeSatelliteTelemetry(satEntry.satrec, new Date(nowMs)) : null),
    [satEntry, nowMs],
  );
  const minuteBucket = Math.floor(nowMs / 60_000);
  const atlasCrossings = useMemo(
    () =>
      satEntry && atlasRois.length > 0
        ? computeUpcomingRoisForSatellite(
            satEntry,
            atlasRois,
            new Date(minuteBucket * 60_000),
            24,
            12,
          )
        : [],
    [satEntry, atlasRois, minuteBucket],
  );

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);

  const upcomingPasses = useMemo(
    () =>
      passes
        .filter((p) => p.norad_id === satellite.norad_id)
        .slice()
        .sort((a, b) => new Date(a.aos_utc).getTime() - new Date(b.aos_utc).getTime()),
    [passes, satellite.norad_id],
  );

  const handleCopySha = async () => {
    try {
      await navigator.clipboard.writeText(satellite.sha256);
      setCopiedSha(true);
      window.setTimeout(() => setCopiedSha(false), 1500);
    } catch {
      // Clipboard unavailable
    }
  };

  return (
    <div className="neton-matte-panel flex h-full w-full flex-col overflow-hidden rounded-[16px] text-[#F2F4F7]">
      <header className="flex items-start justify-between gap-3 border-b border-[rgba(255,255,255,0.08)] px-5 py-4">
        <div className="min-w-0">
          <h2 className="text-[16px] font-semibold leading-tight tracking-[-0.015em] text-[#F2F4F7]">
            {satellite.name}
          </h2>
          <p className="mt-1 text-[11px] tabular-nums text-[#8E949E]">
            NORAD {satellite.norad_id} • {satellite.constellation} • {satellite.sensor_class}
          </p>
          {onToggleTrack && (
            <div className="mt-2.5">
              <button
                type="button"
                aria-pressed={tracking}
                onClick={onToggleTrack}
                className={`inline-flex h-[30px] items-center gap-1.5 rounded-[7px] border px-3 text-[11px] font-semibold transition-colors ${
                  tracking
                    ? "border-[#FFFFFF] bg-[#FFFFFF] text-[#0B0D0F] hover:bg-[#E8EAED]"
                    : "border-[rgba(255,255,255,0.12)] bg-[rgba(255,255,255,0.04)] text-[#F2F4F7] hover:border-[rgba(255,255,255,0.24)]"
                }`}
              >
                <Crosshair className="h-3.5 w-3.5" strokeWidth={1.6} />
                <span>{tracking ? "Tracking Satellite" : "Track Satellite"}</span>
              </button>
            </div>
          )}
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close satellite inspector"
          className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-[rgba(255,255,255,0.10)] bg-[rgba(255,255,255,0.03)] text-[#8E949E] transition-colors hover:border-[rgba(255,255,255,0.22)] hover:text-[#F2F4F7]"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.6} />
        </button>
      </header>

      <div className="neton-scroller flex-1 overflow-y-auto">
        {satellite.is_stale && (
          <div className="border-b border-[rgba(255,255,255,0.08)] px-5 py-3">
            <div className="border-l-2 border-[#D9A85B] pl-3 text-[11.5px] text-[#8E949E]">
              <span className="font-medium text-[#D9A85B]">Stale TLE epoch</span> —{" "}
              <span className="tabular-nums text-[#F2F4F7]">{satellite.tle_age_hours.toFixed(1)} h</span>{" "}
              old. Track predictions may drift along-track.
            </div>
          </div>
        )}

        {/* Telemetry Specifications */}
        <section className="grid grid-cols-2 gap-2 border-b border-[rgba(255,255,255,0.08)] px-5 py-4">
          {telemetry && (
            <>
              <div className="neton-kpi-tile px-3 py-2">
                <div className="text-[10.5px] text-[#8E949E]">Live altitude</div>
                <div className="mt-0.5 text-[14px] font-semibold tabular-nums text-[#F2F4F7]">
                  {telemetry.altKm} km
                </div>
              </div>
              <div className="neton-kpi-tile px-3 py-2">
                <div className="text-[10.5px] text-[#8E949E]">Orbital speed</div>
                <div className="mt-0.5 text-[14px] font-semibold tabular-nums text-[#4CC38A]">
                  {telemetry.speedKmS} km/s
                </div>
              </div>
              <div className="neton-kpi-tile px-3 py-2">
                <div className="text-[10.5px] text-[#8E949E]">Inclination</div>
                <div className="mt-0.5 text-[13px] font-medium tabular-nums text-[#F2F4F7]">
                  {telemetry.inclinationDeg}°
                </div>
              </div>
              <div className="neton-kpi-tile px-3 py-2">
                <div className="text-[10.5px] text-[#8E949E]">Heading</div>
                <div className="mt-0.5 text-[13px] font-medium tabular-nums text-[#F2F4F7]">
                  {telemetry.headingDeg}°
                </div>
              </div>
            </>
          )}
          <div className="neton-kpi-tile px-3 py-2">
            <div className="text-[10.5px] text-[#8E949E]">Resolution</div>
            <div className="mt-0.5 text-[13px] font-medium tabular-nums text-[#F2F4F7]">
              {satellite.nominal_resolution_m >= 1000
                ? `${(satellite.nominal_resolution_m / 1000).toFixed(2)} km`
                : `${satellite.nominal_resolution_m} m`}
            </div>
          </div>
          <div className="neton-kpi-tile px-3 py-2">
            <div className="text-[10.5px] text-[#8E949E]">Swath width</div>
            <div className="mt-0.5 text-[13px] font-medium tabular-nums text-[#F2F4F7]">
              {satellite.swath_km.toLocaleString()} km
            </div>
          </div>
          <div className="col-span-2 flex items-center justify-between px-1 pt-1 text-[11px] tabular-nums text-[#8E949E]">
            <span>TLE {formatUtcShort(satellite.tle_epoch_utc)}</span>
            <span className={satellite.is_stale ? "text-[#D9A85B]" : "text-[#4CC38A]"}>
              Age {satellite.tle_age_hours.toFixed(1)} h
            </span>
          </div>
        </section>

        {/* TLE & Provenance */}
        <section className="border-b border-[rgba(255,255,255,0.08)] px-5 py-4">
          <div className="mb-2 flex items-center justify-between gap-2">
            <h3 className="text-[12px] font-medium text-[#F2F4F7]">Orbital elements</h3>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={handleCopySha}
                className="inline-flex items-center gap-1 font-mono text-[10.5px] text-[#8E949E] transition-colors hover:text-[#F2F4F7]"
                title={satellite.sha256}
              >
                {copiedSha ? (
                  <>
                    <Check className="h-3 w-3 text-[#4CC38A]" strokeWidth={1.6} />
                    <span className="text-[#4CC38A]">Copied</span>
                  </>
                ) : (
                  <>
                    <Copy className="h-3 w-3" strokeWidth={1.5} />
                    <span>{satellite.sha256.slice(0, 12)}…</span>
                  </>
                )}
              </button>
              {satellite.source_url && (
                <a
                  href={satellite.source_url}
                  target="_blank"
                  rel="noreferrer"
                  className="text-[#8E949E] transition-colors hover:text-[#F2F4F7]"
                  title="Open TLE source"
                >
                  <ExternalLink className="h-3.5 w-3.5" strokeWidth={1.5} />
                </a>
              )}
            </div>
          </div>
          <div className="space-y-0.5 overflow-x-auto rounded-[8px] border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] px-2.5 py-2 font-mono text-[10.5px] leading-snug text-[#8E949E]">
            <div className="whitespace-nowrap">{satellite.line1}</div>
            <div className="whitespace-nowrap">{satellite.line2}</div>
          </div>
        </section>

        {/* 24h Atlas ROI Crossings */}
        {atlasCrossings.length > 0 && (
          <section className="border-b border-[rgba(255,255,255,0.08)] px-5 py-4">
            <div className="mb-2 flex items-baseline justify-between">
              <h3 className="text-[12px] font-medium text-[#F2F4F7]">24h Atlas ROI Crossings</h3>
              <span className="text-[11px] tabular-nums text-[#8E949E]">
                {atlasCrossings.length}
              </span>
            </div>
            <div className="divide-y divide-[rgba(255,255,255,0.06)]">
              {atlasCrossings.map((c) => (
                <button
                  key={c.roiId}
                  type="button"
                  onClick={() => onSelectRoi(c.roiId)}
                  className="flex w-full items-center justify-between gap-2 py-2 text-left transition-colors hover:bg-[rgba(255,255,255,0.04)]"
                >
                  <div className="min-w-0">
                    <div className="neton-truncate text-[12px] font-medium text-[#F2F4F7]" title={c.roiName}>
                      {c.roiName}
                    </div>
                    <div className="text-[10.5px] text-[#8E949E]">
                      {c.category} • {c.distKm} km off-nadir
                    </div>
                  </div>
                  <span className="shrink-0 text-[11px] font-medium tabular-nums text-[#D9A85B]">
                    T−{formatMinutesCompact(c.inMinutes)}
                  </span>
                </button>
              ))}
            </div>
          </section>
        )}

        {/* Upcoming Overpasses */}
        <section className="border-b border-[rgba(255,255,255,0.08)] px-5 py-4">
          <div className="mb-2 flex items-baseline justify-between">
            <h3 className="text-[12px] font-medium text-[#F2F4F7]">Upcoming overpasses</h3>
            <span className="text-[11px] tabular-nums text-[#8E949E]">
              {upcomingPasses.length}
            </span>
          </div>

          {upcomingPasses.length === 0 ? (
            <p className="py-2 text-[11.5px] text-[#5F6670]">No overpasses in the current horizon.</p>
          ) : (
            <div className="divide-y divide-[rgba(255,255,255,0.06)]">
              {upcomingPasses.map((p) => {
                const cloudText =
                  p.cloud_cover_forecast_pct !== null
                    ? `${Math.round(p.cloud_cover_forecast_pct)}% cloud`
                    : "n/a";
                return (
                  <button
                    key={p.pass_id}
                    type="button"
                    onClick={() => onSelectRoi(p.roi_id)}
                    className="block w-full py-2.5 text-left transition-colors hover:bg-[rgba(255,255,255,0.04)]"
                  >
                    <div className="flex items-baseline justify-between gap-2">
                      <span className="neton-truncate text-[12px] font-medium text-[#F2F4F7]">
                        {p.roi_id}
                      </span>
                      <span className="shrink-0 text-[11px] tabular-nums text-[#F2F4F7]">
                        {formatCountdown(p.aos_utc, nowMs)}
                      </span>
                    </div>
                    <div className="mt-0.5 flex items-center justify-between gap-2 text-[10.5px] tabular-nums text-[#8E949E]">
                      <span>{formatUtcShort(p.aos_utc).slice(5, 19)} • el {p.max_elevation_deg.toFixed(0)}°</span>
                      <span className={p.recommended_modality === "FORCE_SAR_S5P" ? "text-[#D9A85B]" : "text-[#8E949E]"}>
                        {cloudText}
                      </span>
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </section>

        {/* Captured Chips */}
        <section className="px-5 py-4">
          <div className="mb-2.5 flex items-baseline justify-between">
            <h3 className="text-[12px] font-medium text-[#F2F4F7]">Captured chips</h3>
            <span className="text-[11px] tabular-nums text-[#8E949E]">{chips.length}</span>
          </div>

          {chips.length === 0 ? (
            <p className="py-2 text-[11.5px] text-[#5F6670]">No chips linked to this platform.</p>
          ) : (
            <div className="grid grid-cols-2 gap-3">
              {chips.map((chip) => {
                const thumbPath = pickChipThumbnail(chip);
                return (
                  <button
                    key={chip.chip_id}
                    type="button"
                    onClick={() => onSelectRoi(chip.roi_id)}
                    className="group text-left"
                  >
                    <div className="relative aspect-[4/3] w-full overflow-hidden rounded-[8px] border border-[rgba(255,255,255,0.08)] bg-[#06080A]">
                      {thumbPath ? (
                        <img
                          src={resolveArtifactUrl(thumbPath)}
                          alt={`${chip.roi_id} ${chip.sensor}`}
                          className="h-full w-full object-cover opacity-90 transition-opacity group-hover:opacity-100"
                        />
                      ) : (
                        <div className="flex h-full w-full items-center justify-center text-[10.5px] text-[#5F6670]">
                          No preview
                        </div>
                      )}
                      {chip.optical_occluded && (
                        <span className="absolute left-1.5 top-1.5 rounded-full border border-[rgba(217,168,91,0.45)] bg-[rgba(6,8,10,0.82)] px-1.5 py-0.5 text-[10px] text-[#D9A85B]">
                          Cloud
                        </span>
                      )}
                    </div>
                    <div className="neton-truncate mt-1 text-[11px] font-medium text-[#F2F4F7]">
                      {chip.roi_id}
                    </div>
                    <div className="text-[10.5px] tabular-nums text-[#8E949E]">
                      {formatUtcShort(chip.acquired_at_utc).slice(0, 10)} • {chip.gsd_m} m
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
