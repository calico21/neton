"use client";

/* eslint-disable @next/next/no-img-element */

import { useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  Check,
  Clock,
  Cloud,
  Copy,
  ExternalLink,
  Image as ImageIcon,
  Orbit,
  Radio,
  Satellite,
  X,
} from "lucide-react";
import { formatUtcShort, resolveArtifactUrl } from "@/lib/data_client";
import type { ChipArtifact, OverpassEvent, TleRecord } from "@/lib/types";

export interface SatellitePanelProps {
  satellite: TleRecord;
  passes: OverpassEvent[];
  chips: ChipArtifact[];
  onSelectRoi: (roiId: string) => void;
  onClose: () => void;
}

const SENSOR_BADGE_MAP: Record<TleRecord["sensor_class"], { label: string; cls: string }> = {
  SAR_C: {
    label: "SAR_C",
    cls: "border-signalCyan/40 bg-signalCyan/10 text-signalCyan",
  },
  OPTICAL_MSI: {
    label: "OPTICAL_MSI",
    cls: "border-signalEmerald/40 bg-signalEmerald/10 text-signalEmerald",
  },
  THERMAL_TIRS: {
    label: "THERMAL_TIRS",
    cls: "border-signalAmber/40 bg-signalAmber/10 text-signalAmber",
  },
  ATMOS_TROPOMI: {
    label: "ATMOS_TROPOMI",
    cls: "border-purple-400/40 bg-purple-400/10 text-purple-300",
  },
  VIIRS_THERMAL: {
    label: "VIIRS_THERMAL",
    cls: "border-orange-400/40 bg-orange-400/10 text-orange-300",
  },
};

const MODALITY_BADGE: Record<OverpassEvent["recommended_modality"], string> = {
  OPTICAL_OK: "border-signalEmerald/40 bg-signalEmerald/10 text-signalEmerald",
  FORCE_SAR_S5P: "border-signalAmber/40 bg-signalAmber/10 text-signalAmber",
  THERMAL_NIGHT_OK: "border-signalCyan/40 bg-signalCyan/10 text-signalCyan",
  UNKNOWN: "border-hairline bg-panelAlt text-textMuted",
};

function formatCountdown(targetIso: string, nowMs: number): string {
  const targetMs = new Date(targetIso).getTime();
  if (Number.isNaN(targetMs)) return "—";
  const diffS = Math.round((targetMs - nowMs) / 1000);
  if (diffS <= 0) return diffS > -300 ? "IN_PASS" : "PAST";
  const h = Math.floor(diffS / 3600);
  const m = Math.floor((diffS % 3600) / 60);
  const s = diffS % 60;
  if (h >= 24) {
    const d = Math.floor(h / 24);
    return `T-${d}d ${String(h % 24).padStart(2, "0")}h`;
  }
  return `T-${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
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
  onSelectRoi,
  onClose,
}: SatellitePanelProps) {
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const [copiedSha, setCopiedSha] = useState(false);

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);

  const upcomingPasses = useMemo(() => {
    return passes
      .filter((p) => p.norad_id === satellite.norad_id)
      .slice()
      .sort((a, b) => new Date(a.aos_utc).getTime() - new Date(b.aos_utc).getTime());
  }, [passes, satellite.norad_id]);

  const sensorBadge = SENSOR_BADGE_MAP[satellite.sensor_class];

  const handleCopySha = async () => {
    try {
      await navigator.clipboard.writeText(satellite.sha256);
      setCopiedSha(true);
      window.setTimeout(() => setCopiedSha(false), 1500);
    } catch {
      // Clipboard unavailable in insecure context
    }
  };

  return (
    <aside className="flex h-full w-full max-w-[420px] flex-col border-l border-hairline bg-panel text-[#E5EDF5]">
      {/* Header */}
      <header className="flex items-start justify-between gap-3 border-b border-hairline bg-obsidian/70 px-4 py-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <Satellite className="h-4 w-4 shrink-0 text-signalCyan" />
            <h2 className="truncate font-mono text-sm font-semibold tracking-wide text-white">
              {satellite.name}
            </h2>
          </div>
          <div className="mt-1.5 flex flex-wrap items-center gap-1.5 font-mono text-[10px]">
            <span className="rounded border border-hairline bg-panelAlt px-1.5 py-0.5 text-textMuted">
              NORAD {satellite.norad_id}
            </span>
            <span className="rounded border border-hairline bg-panelAlt px-1.5 py-0.5 text-[#CBD5E1]">
              {satellite.constellation}
            </span>
            <span className={`rounded border px-1.5 py-0.5 ${sensorBadge.cls}`}>
              {sensorBadge.label}
            </span>
            <span className="rounded border border-hairline bg-obsidian px-1.5 py-0.5 text-signalCyan">
              {satellite.pass_direction_now}
            </span>
          </div>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close satellite panel"
          className="rounded border border-hairline bg-panelAlt p-1 text-textMuted transition hover:border-signalCyan/50 hover:text-white"
        >
          <X className="h-4 w-4" />
        </button>
      </header>

      <div className="flex-1 space-y-4 overflow-y-auto px-4 py-3">
        {/* Stale TLE Warning */}
        {satellite.is_stale && (
          <div className="flex items-start gap-2 rounded border border-signalAmber/50 bg-signalAmber/10 px-3 py-2 text-[11px] text-signalAmber">
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <div>
              <div className="font-mono font-semibold uppercase tracking-wider">
                STALE TLE EPOCH
              </div>
              <p className="mt-0.5 text-signalAmber/90">
                Orbital elements are {satellite.tle_age_hours.toFixed(1)}h old. Ground track
                and pass times may exhibit along-track drift.
              </p>
            </div>
          </div>
        )}

        {/* Telemetry Grid */}
        <section className="grid grid-cols-2 gap-2">
          <div className="rounded border border-hairline bg-obsidian/80 p-2.5">
            <div className="text-[10px] uppercase tracking-wider text-textMuted">
              Nominal Resolution
            </div>
            <div className="mt-0.5 font-mono text-sm font-semibold text-white">
              {satellite.nominal_resolution_m >= 1000
                ? `${(satellite.nominal_resolution_m / 1000).toFixed(2)} km`
                : `${satellite.nominal_resolution_m} m`}
            </div>
          </div>
          <div className="rounded border border-hairline bg-obsidian/80 p-2.5">
            <div className="text-[10px] uppercase tracking-wider text-textMuted">Swath Width</div>
            <div className="mt-0.5 font-mono text-sm font-semibold text-white">
              {satellite.swath_km.toLocaleString()} km
            </div>
          </div>
          <div className="rounded border border-hairline bg-obsidian/80 p-2.5">
            <div className="text-[10px] uppercase tracking-wider text-textMuted">TLE Epoch (UTC)</div>
            <div className="mt-0.5 font-mono text-[11px] text-[#E5EDF5]">
              {formatUtcShort(satellite.tle_epoch_utc)}
            </div>
          </div>
          <div className="rounded border border-hairline bg-obsidian/80 p-2.5">
            <div className="text-[10px] uppercase tracking-wider text-textMuted">TLE Age</div>
            <div
              className={`mt-0.5 flex items-center gap-1.5 font-mono text-sm font-semibold ${
                satellite.is_stale ? "text-signalAmber" : "text-signalEmerald"
              }`}
            >
              <span>{satellite.tle_age_hours.toFixed(1)} h</span>
              {satellite.is_stale && (
                <span className="rounded border border-signalAmber/50 bg-signalAmber/10 px-1 py-0.2 text-[9px]">
                  STALE
                </span>
              )}
            </div>
          </div>
        </section>

        {/* Provenance SHA-256 + TLE */}
        <section className="rounded border border-hairline bg-obsidian/80 p-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[10px] uppercase tracking-wider text-textMuted">
              TLE Artifact SHA-256
            </span>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={handleCopySha}
                className="flex items-center gap-1 rounded border border-hairline bg-panel px-1.5 py-0.5 font-mono text-[10px] text-textMuted transition hover:border-signalCyan/40 hover:text-white"
                title={satellite.sha256}
              >
                {copiedSha ? (
                  <>
                    <Check className="h-3 w-3 text-signalEmerald" />
                    <span className="text-signalEmerald">COPIED</span>
                  </>
                ) : (
                  <>
                    <Copy className="h-3 w-3" />
                    <span>{satellite.sha256.slice(0, 12)}…</span>
                  </>
                )}
              </button>
              {satellite.source_url && (
                <a
                  href={satellite.source_url}
                  target="_blank"
                  rel="noreferrer"
                  className="rounded border border-hairline bg-panel p-0.5 text-textMuted hover:border-signalCyan/40 hover:text-signalCyan"
                  title="Open TLE source URL"
                >
                  <ExternalLink className="h-3 w-3" />
                </a>
              )}
            </div>
          </div>
          <div className="mt-2 space-y-0.5 overflow-x-auto rounded border border-hairline/70 bg-panel px-2 py-1.5 font-mono text-[9px] leading-tight text-[#94A3B8]">
            <div className="whitespace-nowrap">{satellite.line1}</div>
            <div className="whitespace-nowrap">{satellite.line2}</div>
          </div>
        </section>

        {/* Upcoming Pass Countdown List */}
        <section>
          <div className="mb-2 flex items-center justify-between">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[#CBD5E1]">
              <Orbit className="h-3.5 w-3.5 text-signalCyan" />
              <span>Upcoming ROI Overpasses</span>
            </div>
            <span className="font-mono text-[10px] text-textMuted">
              {upcomingPasses.length} scheduled
            </span>
          </div>

          {upcomingPasses.length === 0 ? (
            <div className="rounded border border-dashed border-hairline bg-obsidian/50 px-3 py-4 text-center font-mono text-[11px] text-textMuted">
              NO_UPCOMING_PASSES_IN_HORIZON
            </div>
          ) : (
            <div className="space-y-1.5">
              {upcomingPasses.map((p) => {
                const countdown = formatCountdown(p.aos_utc, nowMs);
                const cloudText =
                  p.cloud_cover_forecast_pct !== null
                    ? `${Math.round(p.cloud_cover_forecast_pct)}%`
                    : "N/A";
                return (
                  <button
                    key={p.pass_id}
                    type="button"
                    onClick={() => onSelectRoi(p.roi_id)}
                    className="group w-full rounded border border-hairline bg-obsidian/80 px-2.5 py-2 text-left transition hover:border-signalCyan/50 hover:bg-panelAlt"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-mono text-[11px] font-semibold text-white group-hover:text-signalCyan">
                        {p.roi_id}
                      </span>
                      <span className="flex items-center gap-1 font-mono text-[11px] font-semibold text-signalCyan">
                        <Clock className="h-3 w-3" />
                        {countdown}
                      </span>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center justify-between gap-2 font-mono text-[10px] text-textMuted">
                      <span>AOS {formatUtcShort(p.aos_utc)}</span>
                      <span>EL {p.max_elevation_deg.toFixed(0)}° · {p.pass_direction}</span>
                    </div>
                    <div className="mt-1.5 flex items-center justify-between gap-2">
                      <span className="flex items-center gap-1 font-mono text-[10px] text-[#CBD5E1]">
                        <Cloud className="h-3 w-3 text-textMuted" />
                        Cloud: {cloudText}
                        <span className="text-textMuted">({p.weather_source})</span>
                      </span>
                      <span
                        className={`rounded border px-1.5 py-0.5 font-mono text-[9px] font-semibold ${MODALITY_BADGE[p.recommended_modality]}`}
                      >
                        {p.recommended_modality}
                      </span>
                    </div>
                  </button>
                );
              })}
            </div>
          )}
        </section>

        {/* Real Captured Chip Gallery */}
        <section>
          <div className="mb-2 flex items-center justify-between">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[#CBD5E1]">
              <ImageIcon className="h-3.5 w-3.5 text-signalEmerald" />
              <span>Captured Chip Archive</span>
            </div>
            <span className="font-mono text-[10px] text-textMuted">
              {chips.length} real chips
            </span>
          </div>

          {chips.length === 0 ? (
            <div className="rounded border border-dashed border-hairline bg-obsidian/50 px-3 py-5 text-center font-mono text-[11px] text-textMuted">
              <Radio className="mx-auto mb-1.5 h-4 w-4 text-textMuted/70" />
              NO_RECENT_PASS — zero chips linked to this platform in current bundle.
            </div>
          ) : (
            <div className="grid grid-cols-2 gap-2">
              {chips.map((chip) => {
                const thumbPath = pickChipThumbnail(chip);
                return (
                  <button
                    key={chip.chip_id}
                    type="button"
                    onClick={() => onSelectRoi(chip.roi_id)}
                    className="group overflow-hidden rounded border border-hairline bg-obsidian/80 text-left transition hover:border-signalCyan/50"
                  >
                    <div className="relative aspect-[4/3] w-full bg-[#06080B]">
                      {thumbPath ? (
                        <img
                          src={resolveArtifactUrl(thumbPath)}
                          alt={`${chip.roi_id} ${chip.sensor}`}
                          className="h-full w-full object-cover transition group-hover:scale-[1.03]"
                        />
                      ) : (
                        <div className="flex h-full w-full items-center justify-center font-mono text-[10px] text-textMuted">
                          NO_PREVIEW
                        </div>
                      )}
                      {chip.optical_occluded && (
                        <span className="absolute left-1 top-1 rounded border border-signalAmber/60 bg-obsidian/90 px-1 py-0.5 font-mono text-[8px] font-semibold text-signalAmber">
                          OCCLUDED
                        </span>
                      )}
                      <span className="absolute bottom-1 right-1 rounded bg-obsidian/85 px-1 py-0.5 font-mono text-[8px] text-[#CBD5E1]">
                        {chip.gsd_m}m
                      </span>
                    </div>
                    <div className="space-y-0.5 px-2 py-1.5">
                      <div className="truncate font-mono text-[10px] font-semibold text-white group-hover:text-signalCyan">
                        {chip.roi_id}
                      </div>
                      <div className="font-mono text-[9px] text-textMuted">
                        {formatUtcShort(chip.acquired_at_utc)}
                      </div>
                      <div className="flex items-center justify-between font-mono text-[9px] text-textMuted">
                        <span>{chip.sensor}</span>
                        <span title={chip.sha256}>{chip.sha256.slice(0, 8)}…</span>
                      </div>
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
