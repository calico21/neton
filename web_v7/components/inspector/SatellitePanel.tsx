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
  const atlasCrossings = useMemo(
    () =>
      satEntry && atlasRois.length > 0
        ? computeUpcomingRoisForSatellite(satEntry, atlasRois, new Date(Math.floor(nowMs / 60_000) * 60_000), 24, 12)
        : [],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [satEntry, atlasRois, Math.floor(nowMs / 60_000)],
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
    <aside className="flex h-full w-full flex-col bg-surface text-ink">
      {/* Header */}
      <header className="flex items-start justify-between gap-3 border-b border-rule px-5 py-4">
        <div className="min-w-0">
          <h2 className="truncate text-[18px] font-medium leading-tight tracking-[-0.01em] text-ink">
            {satellite.name}
          </h2>
          <p className="mt-1 font-mono text-[11px] tabular-nums text-inkMuted">
            NORAD {satellite.norad_id} · {satellite.constellation} · {satellite.sensor_class}
          </p>
          <div className="mt-2 flex items-center gap-2">
            {onToggleTrack && (
              <button
                type="button"
                onClick={onToggleTrack}
                className={`inline-flex items-center gap-1.5 border px-2 py-0.5 font-mono text-[10px] transition-colors ${
                  tracking
                    ? "border-accent bg-accent/20 text-ink"
                    : "border-rule bg-canvas text-inkMuted hover:text-ink"
                }`}
              >
                <Crosshair className="h-3 w-3" strokeWidth={1.6} />
                <span>{tracking ? "Tracking Sat" : "Track Sat"}</span>
              </button>
            )}
          </div>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close satellite inspector"
          className="p-1 text-inkDim transition-colors hover:text-ink"
        >
          <X className="h-4 w-4" strokeWidth={1.5} />
        </button>
      </header>

      <div className="flex-1 overflow-y-auto">
        {satellite.is_stale && (
          <div className="border-b border-rule px-5 py-3">
            <div className="border-l-2 border-warn pl-3 text-[12px] text-inkMuted">
              <span className="font-medium text-warn">Stale TLE epoch</span> —{" "}
              <span className="font-mono tabular-nums">{satellite.tle_age_hours.toFixed(1)} h</span>{" "}
              old. Track predictions may drift along-track.
            </div>
          </div>
        )}

        {/* Telemetry Specifications */}
        <section className="grid grid-cols-2 gap-x-6 gap-y-3 border-b border-rule px-5 py-4">
          {telemetry && (
            <>
              <div>
                <div className="text-[11px] text-inkDim">Live altitude</div>
                <div className="mt-0.5 font-mono text-[13px] tabular-nums text-accent">
                  {telemetry.altKm} km
                </div>
              </div>
              <div>
                <div className="text-[11px] text-inkDim">Orbital speed</div>
                <div className="mt-0.5 font-mono text-[13px] tabular-nums text-ok">
                  {telemetry.speedKmS} km/s
                </div>
              </div>
              <div>
                <div className="text-[11px] text-inkDim">Inclination</div>
                <div className="mt-0.5 font-mono text-[13px] tabular-nums text-ink">
                  {telemetry.inclinationDeg}°
                </div>
              </div>
              <div>
                <div className="text-[11px] text-inkDim">Ground track heading</div>
                <div className="mt-0.5 font-mono text-[13px] tabular-nums text-ink">
                  {telemetry.headingDeg}°
                </div>
              </div>
            </>
          )}
          <div>
            <div className="text-[11px] text-inkDim">Resolution</div>
            <div className="mt-0.5 font-mono text-[13px] tabular-nums text-ink">
              {satellite.nominal_resolution_m >= 1000
                ? `${(satellite.nominal_resolution_m / 1000).toFixed(2)} km`
                : `${satellite.nominal_resolution_m} m`}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-inkDim">Swath width</div>
            <div className="mt-0.5 font-mono text-[13px] tabular-nums text-ink">
              {satellite.swath_km.toLocaleString()} km
            </div>
          </div>
          <div>
            <div className="text-[11px] text-inkDim">TLE epoch (UTC)</div>
            <div className="mt-0.5 font-mono text-[11px] tabular-nums text-ink">
              {formatUtcShort(satellite.tle_epoch_utc)}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-inkDim">TLE age</div>
            <div
              className={`mt-0.5 font-mono text-[13px] tabular-nums ${
                satellite.is_stale ? "text-warn" : "text-ok"
              }`}
            >
              {satellite.tle_age_hours.toFixed(1)} h
            </div>
          </div>
        </section>

        {/* TLE & Provenance */}
        <section className="border-b border-rule px-5 py-4">
          <div className="mb-2 flex items-center justify-between gap-2">
            <h3 className="text-[12px] font-medium text-ink">Orbital elements</h3>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={handleCopySha}
                className="inline-flex items-center gap-1 font-mono text-[10px] text-inkMuted transition-colors hover:text-ink"
                title={satellite.sha256}
              >
                {copiedSha ? (
                  <>
                    <Check className="h-3 w-3 text-ok" strokeWidth={1.5} />
                    <span className="text-ok">Copied</span>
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
                  className="text-inkDim transition-colors hover:text-accent"
                  title="Open TLE source"
                >
                  <ExternalLink className="h-3.5 w-3.5" strokeWidth={1.5} />
                </a>
              )}
            </div>
          </div>
          <div className="space-y-0.5 overflow-x-auto bg-canvas px-2.5 py-2 font-mono text-[10px] leading-snug text-inkMuted">
            <div className="whitespace-nowrap">{satellite.line1}</div>
            <div className="whitespace-nowrap">{satellite.line2}</div>
          </div>
        </section>

        {/* 24h Atlas ROI Crossings (SGP4 over 337 ROIs) */}
        {atlasCrossings.length > 0 && (
          <section className="border-b border-rule px-5 py-4">
            <div className="mb-2 flex items-baseline justify-between">
              <h3 className="text-[12px] font-medium text-ink">24h Atlas ROI Crossings</h3>
              <span className="font-mono text-[10px] tabular-nums text-inkDim">
                {atlasCrossings.length}
              </span>
            </div>
            <div className="divide-y divide-ruleSubtle">
              {atlasCrossings.map((c) => (
                <button
                  key={c.roiId}
                  type="button"
                  onClick={() => onSelectRoi(c.roiId)}
                  className="flex w-full items-center justify-between gap-2 py-2 text-left hover:bg-elevated/60"
                >
                  <div className="min-w-0">
                    <div className="truncate text-[11.5px] font-medium text-ink">
                      {c.roiName}
                    </div>
                    <div className="font-mono text-[9.5px] text-inkDim">
                      {c.category} · {c.distKm} km off-nadir
                    </div>
                  </div>
                  <span className="shrink-0 font-mono text-[10.5px] tabular-nums text-accent">
                    T−{formatMinutesCompact(c.inMinutes)}
                  </span>
                </button>
              ))}
            </div>
          </section>
        )}

        {/* Upcoming Overpasses */}
        <section className="border-b border-rule px-5 py-4">
          <div className="mb-2 flex items-baseline justify-between">
            <h3 className="text-[12px] font-medium text-ink">Upcoming overpasses</h3>
            <span className="font-mono text-[10px] tabular-nums text-inkDim">
              {upcomingPasses.length}
            </span>
          </div>

          {upcomingPasses.length === 0 ? (
            <p className="py-2 text-[12px] text-inkDim">No overpasses in the current horizon.</p>
          ) : (
            <div className="divide-y divide-ruleSubtle">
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
                    className="block w-full py-2.5 text-left transition-colors hover:bg-elevated/60"
                  >
                    <div className="flex items-baseline justify-between gap-2">
                      <span className="truncate text-[12px] font-medium text-ink">
                        {p.roi_id}
                      </span>
                      <span className="shrink-0 font-mono text-[11px] tabular-nums text-accent">
                        {formatCountdown(p.aos_utc, nowMs)}
                      </span>
                    </div>
                    <div className="mt-0.5 flex items-center justify-between gap-2 font-mono text-[10px] tabular-nums text-inkDim">
                      <span>{formatUtcShort(p.aos_utc).slice(5, 19)} · el {p.max_elevation_deg.toFixed(0)}°</span>
                      <span className={p.recommended_modality === "FORCE_SAR_S5P" ? "text-warn" : "text-inkMuted"}>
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
            <h3 className="text-[12px] font-medium text-ink">Captured chips</h3>
            <span className="font-mono text-[10px] tabular-nums text-inkDim">{chips.length}</span>
          </div>

          {chips.length === 0 ? (
            <p className="py-2 text-[12px] text-inkDim">No chips linked to this platform.</p>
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
                    <div className="relative aspect-[4/3] w-full overflow-hidden bg-canvas">
                      {thumbPath ? (
                        <img
                          src={resolveArtifactUrl(thumbPath)}
                          alt={`${chip.roi_id} ${chip.sensor}`}
                          className="h-full w-full object-cover opacity-90 transition-opacity group-hover:opacity-100"
                        />
                      ) : (
                        <div className="flex h-full w-full items-center justify-center font-mono text-[10px] text-inkDim">
                          No preview
                        </div>
                      )}
                      {chip.optical_occluded && (
                        <span className="absolute left-1 top-1 bg-canvas/85 px-1 font-mono text-[9px] text-warn">
                          Cloud
                        </span>
                      )}
                    </div>
                    <div className="mt-1 truncate text-[11px] font-medium text-ink group-hover:text-accent">
                      {chip.roi_id}
                    </div>
                    <div className="font-mono text-[10px] tabular-nums text-inkDim">
                      {formatUtcShort(chip.acquired_at_utc).slice(0, 10)} · {chip.gsd_m} m
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </section>
      </div>
    </aside>
  );
}
