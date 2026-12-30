"use client";

/* eslint-disable @next/next/no-img-element */

import { useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  CloudOff,
  Crosshair,
  ExternalLink,
  FileText,
  Layers,
  MapPin,
  Orbit,
  Scale,
  X,
  Zap,
} from "lucide-react";
import { formatUtcShort, resolveArtifactUrl } from "@/lib/data_client";
import type {
  AssertionRelation,
  ChannelPrediction,
  ChipPair,
  OverpassEvent,
  PhysicalFeatureRecord,
  RoiDefinition,
  RoiDetectionsPayload,
  SurpriseEvent,
} from "@/lib/types";

export interface RoiDrawerProps {
  roi: RoiDefinition;
  chipPairs: ChipPair[];
  detections: RoiDetectionsPayload | null;
  surpriseEvent: SurpriseEvent | null;
  nextPass: OverpassEvent | null;
  onSelectSatellite: (noradId: number) => void;
  onInjectShock: (nodeId: string) => void;
  onClose: () => void;
}

const BAND_ORDER = ["rgb", "swir", "diff", "sar_vv"] as const;
type ComparatorBand = (typeof BAND_ORDER)[number];

const BAND_LABEL: Record<ComparatorBand, string> = {
  rgb: "RGB",
  swir: "SWIR",
  diff: "DIFF",
  sar_vv: "SAR_VV",
};

const RELATION_STYLE: Record<AssertionRelation, string> = {
  CORROBORATES: "border-signalEmerald/50 bg-signalEmerald/10 text-signalEmerald",
  CONTRADICTS: "border-signalCrimson/50 bg-signalCrimson/10 text-signalCrimson",
  NEUTRAL: "border-hairline bg-panelAlt text-textMuted",
};

const CONFIDENCE_STYLE: Record<PhysicalFeatureRecord["confidence"], string> = {
  HIGH: "border-signalEmerald/40 bg-signalEmerald/10 text-signalEmerald",
  MEDIUM: "border-signalCyan/40 bg-signalCyan/10 text-signalCyan",
  LOW: "border-signalAmber/40 bg-signalAmber/10 text-signalAmber",
  OCCLUDED: "border-signalCrimson/40 bg-signalCrimson/10 text-signalCrimson",
};

const STANDARD_FALLBACK_MODALITIES = [
  "SAR_VV_VH",
  "NO2_PLUME",
  "FIRMS_VIIRS",
  "OPEN_METEO",
] as const;

function getAvailableBands(pair: ChipPair | null): ComparatorBand[] {
  if (!pair) return [];
  const available: ComparatorBand[] = [];
  for (const band of BAND_ORDER) {
    if (band === "diff") {
      if (
        pair.diff_overlay_path ||
        pair.latest_chip.overlay_paths.diff ||
        pair.previous_chip.overlay_paths.diff
      ) {
        available.push("diff");
      }
      continue;
    }
    if (pair.latest_chip.overlay_paths[band] || pair.previous_chip.overlay_paths[band]) {
      available.push(band);
    }
  }
  return available;
}

function AcGaugeBar({ ch }: { ch: ChannelPrediction }) {
  const vals = [ch.aci_low, ch.aci_high, ch.y_hat, ch.persistence_y_hat];
  if (ch.y_obs !== null) vals.push(ch.y_obs);
  if (ch.climatology_y_hat !== null) vals.push(ch.climatology_y_hat);

  const rawMin = Math.min(...vals);
  const rawMax = Math.max(...vals);
  const pad = Math.max(Math.abs(rawMax - rawMin) * 0.16, Math.abs(ch.y_hat) * 0.1, 0.5);
  const minVal = rawMin - pad;
  const maxVal = rawMax + pad;
  const span = Math.max(maxVal - minVal, 1e-6);

  const pct = (v: number) => Math.max(0, Math.min(100, ((v - minVal) / span) * 100));

  const bandLeft = pct(Math.min(ch.aci_low, ch.aci_high));
  const bandRight = pct(Math.max(ch.aci_low, ch.aci_high));
  const yHatPct = pct(ch.y_hat);
  const persistPct = pct(ch.persistence_y_hat);
  const obsPct = ch.y_obs !== null ? pct(ch.y_obs) : null;
  const obsInside =
    ch.y_obs !== null && ch.y_obs >= ch.aci_low && ch.y_obs <= ch.aci_high;

  return (
    <div className="rounded border border-hairline bg-obsidian/80 p-2.5">
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono text-[11px] font-semibold text-white">{ch.channel}</span>
        {ch.surprise_score !== null ? (
          <span
            className={`rounded border px-1.5 py-0.5 font-mono text-[9px] font-semibold ${
              Math.abs(ch.surprise_score) >= 2.0
                ? "border-signalCrimson/50 bg-signalCrimson/10 text-signalCrimson"
                : Math.abs(ch.surprise_score) >= 1.0
                  ? "border-signalAmber/50 bg-signalAmber/10 text-signalAmber"
                  : "border-signalEmerald/40 bg-signalEmerald/10 text-signalEmerald"
            }`}
          >
            S = {ch.surprise_score >= 0 ? "+" : ""}
            {ch.surprise_score.toFixed(2)}
          </span>
        ) : (
          <span className="rounded border border-hairline bg-panelAlt px-1.5 py-0.5 font-mono text-[9px] text-textMuted">
            PRE_PASS
          </span>
        )}
      </div>

      {/* Horizontal visual bar gauge */}
      <div className="relative mt-3 h-5 w-full rounded border border-hairline/70 bg-panel">
        {/* ACI prediction interval */}
        <div
          className="absolute top-1 bottom-1 rounded-sm border border-signalCyan/50 bg-signalCyan/20"
          style={{
            left: `${bandLeft}%`,
            width: `${Math.max(1.5, bandRight - bandLeft)}%`,
          }}
          title={`ACI [${ch.aci_low.toFixed(3)}, ${ch.aci_high.toFixed(3)}]`}
        />
        {/* Persistence baseline tick */}
        <div
          className="absolute top-0.5 bottom-0.5 w-0.5 bg-[#64748B]"
          style={{ left: `${persistPct}%` }}
          title={`Persistence y_hat: ${ch.persistence_y_hat.toFixed(3)}`}
        />
        {/* Model y_hat tick */}
        <div
          className="absolute top-0 bottom-0 w-0.5 bg-signalCyan"
          style={{ left: `${yHatPct}%` }}
          title={`Model y_hat: ${ch.y_hat.toFixed(3)}`}
        />
        {/* Observed y_obs marker */}
        {obsPct !== null && (
          <div
            className={`absolute top-1/2 h-3 w-3 -translate-x-1/2 -translate-y-1/2 rotate-45 border border-obsidian ${
              obsInside ? "bg-signalEmerald" : "bg-signalCrimson"
            }`}
            style={{ left: `${obsPct}%` }}
            title={`Observed y_obs: ${ch.y_obs?.toFixed(3)} (${obsInside ? "IN_BAND" : "OUT_OF_BAND"})`}
          />
        )}
      </div>

      <div className="mt-2 grid grid-cols-3 gap-x-2 gap-y-1 font-mono text-[10px]">
        <div>
          <span className="text-textMuted">y_hat </span>
          <span className="text-signalCyan">{ch.y_hat.toFixed(3)}</span>
        </div>
        <div>
          <span className="text-textMuted">y_obs </span>
          <span className={ch.y_obs === null ? "text-textMuted" : obsInside ? "text-signalEmerald" : "text-signalCrimson"}>
            {ch.y_obs !== null ? ch.y_obs.toFixed(3) : "—"}
          </span>
        </div>
        <div>
          <span className="text-textMuted">ν </span>
          <span className="text-[#E5EDF5]">
            {ch.nu_residual !== null
              ? `${ch.nu_residual >= 0 ? "+" : ""}${ch.nu_residual.toFixed(3)}`
              : "—"}
          </span>
        </div>
        <div className="col-span-2">
          <span className="text-textMuted">ACI </span>
          <span className="text-[#CBD5E1]">
            [{ch.aci_low.toFixed(3)}, {ch.aci_high.toFixed(3)}]
          </span>
        </div>
        <div>
          <span className="text-textMuted">pers </span>
          <span className="text-[#94A3B8]">{ch.persistence_y_hat.toFixed(3)}</span>
        </div>
      </div>
    </div>
  );
}

export function RoiDrawer({
  roi,
  chipPairs,
  detections,
  surpriseEvent,
  nextPass,
  onSelectSatellite,
  onInjectShock,
  onClose,
}: RoiDrawerProps) {
  const [selectedPairIdx, setSelectedPairIdx] = useState(0);
  const [splitPct, setSplitPct] = useState(50);

  const safePairIdx = selectedPairIdx < chipPairs.length ? selectedPairIdx : 0;
  const activePair = chipPairs.length > 0 ? chipPairs[safePairIdx] : null;
  const availableBands = useMemo(() => getAvailableBands(activePair), [activePair]);

  const [selectedBand, setSelectedBand] = useState<ComparatorBand>(
    availableBands[0] ?? "rgb",
  );

  useEffect(() => {
    setSelectedPairIdx(0);
    setSplitPct(50);
  }, [roi.roi_id]);

  useEffect(() => {
    if (availableBands.length > 0 && !availableBands.includes(selectedBand)) {
      setSelectedBand(availableBands[0]);
    }
  }, [availableBands, selectedBand]);

  const opticalOccluded =
    Boolean(detections?.optical_occluded) ||
    Boolean(activePair?.optical_occluded) ||
    Boolean(activePair?.latest_chip.optical_occluded);

  const activeFallbacks = useMemo(() => {
    const s = new Set<string>();
    for (const m of detections?.fallback_used ?? []) s.add(m.toUpperCase());
    for (const m of activePair?.fallback_modalities ?? []) s.add(m.toUpperCase());
    return s;
  }, [detections, activePair]);

  const prevImgRel = useMemo(() => {
    if (!activePair) return null;
    if (selectedBand === "diff") return null;
    return activePair.previous_chip.overlay_paths[selectedBand] ?? null;
  }, [activePair, selectedBand]);

  const latestImgRel = useMemo(() => {
    if (!activePair) return null;
    if (selectedBand === "diff") {
      return (
        activePair.diff_overlay_path ??
        activePair.latest_chip.overlay_paths.diff ??
        activePair.previous_chip.overlay_paths.diff ??
        null
      );
    }
    return activePair.latest_chip.overlay_paths[selectedBand] ?? null;
  }, [activePair, selectedBand]);

  const canSwipeCompare =
    selectedBand !== "diff" && prevImgRel !== null && latestImgRel !== null;

  const shockTargetNode = roi.linked_node_ids[0] || roi.roi_id;

  return (
    <aside className="flex h-full w-full max-w-[490px] flex-col border-l border-hairline bg-panel text-[#E5EDF5]">
      {/* Header */}
      <header className="border-b border-hairline bg-obsidian/70 px-4 py-3">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <MapPin className="h-4 w-4 shrink-0 text-signalCyan" />
              <h2 className="truncate text-sm font-semibold text-white">{roi.name}</h2>
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-1.5 font-mono text-[10px]">
              <span className="rounded border border-hairline bg-panelAlt px-1.5 py-0.5 text-signalCyan">
                {roi.roi_id}
              </span>
              <span className="rounded border border-hairline bg-panelAlt px-1.5 py-0.5 uppercase text-[#CBD5E1]">
                {roi.category.replace("_", " ")}
              </span>
              <span className="text-textMuted">
                {roi.country} · {roi.region}
              </span>
            </div>
            <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 font-mono text-[10px] text-textMuted">
              <span>
                {roi.lat.toFixed(4)}°, {roi.lon.toFixed(4)}°
              </span>
              <span>H3 r5:{roi.h3_r5}</span>
              <span>r7:{roi.h3_r7}</span>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close ROI drawer"
            className="rounded border border-hairline bg-panelAlt p-1 text-textMuted transition hover:border-signalCyan/50 hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Action Strip */}
        <div className="mt-2.5 flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => onInjectShock(shockTargetNode)}
            className="flex items-center gap-1.5 rounded border border-signalCrimson/50 bg-signalCrimson/15 px-2.5 py-1 font-mono text-[10px] font-semibold text-signalCrimson transition hover:bg-signalCrimson/25"
          >
            <Zap className="h-3.5 w-3.5" />
            <span>Simulate -50% Shock on Graph</span>
          </button>
          {nextPass && (
            <button
              type="button"
              onClick={() => onSelectSatellite(nextPass.norad_id)}
              className="flex items-center gap-1.5 rounded border border-hairline bg-panelAlt px-2 py-1 font-mono text-[10px] text-[#CBD5E1] transition hover:border-signalCyan/50 hover:text-signalCyan"
              title="Inspect satellite"
            >
              <Orbit className="h-3 w-3 text-signalCyan" />
              <span className="truncate">{nextPass.satellite_name}</span>
              <span
                className={
                  nextPass.recommended_modality === "FORCE_SAR_S5P"
                    ? "text-signalAmber"
                    : "text-signalEmerald"
                }
              >
                {nextPass.recommended_modality}
              </span>
            </button>
          )}
        </div>
      </header>

      <div className="flex-1 space-y-4 overflow-y-auto px-4 py-3">
        {/* Cloud Honesty Banner */}
        {opticalOccluded && (
          <section className="rounded border border-signalAmber/60 bg-signalAmber/10 px-3 py-2.5">
            <div className="flex items-start gap-2">
              <CloudOff className="mt-0.5 h-4 w-4 shrink-0 text-signalAmber" />
              <div className="min-w-0 flex-1">
                <div className="font-mono text-[11px] font-semibold uppercase tracking-wider text-signalAmber">
                  OPTICAL OCCLUDED — CLOUD HONESTY FALLBACK ACTIVE
                </div>
                <p className="mt-1 text-[11px] leading-snug text-signalAmber/90">
                  {activePair?.latest_chip.fallback_reason ||
                    "Optical imagery is obscured by cloud cover or haze; relying on non-optical fallback modalities."}
                </p>
                <div className="mt-2 flex flex-wrap gap-1.5 font-mono text-[9px]">
                  {STANDARD_FALLBACK_MODALITIES.map((mod) => {
                    const isReported = activeFallbacks.has(mod);
                    return (
                      <span
                        key={mod}
                        className={`rounded border px-1.5 py-0.5 ${
                          isReported || activeFallbacks.size === 0
                            ? "border-signalAmber/50 bg-obsidian/70 text-signalAmber"
                            : "border-hairline bg-obsidian/40 text-textMuted"
                        }`}
                      >
                        {mod}
                      </span>
                    );
                  })}
                  {Array.from(activeFallbacks)
                    .filter(
                      (m) =>
                        !STANDARD_FALLBACK_MODALITIES.includes(
                          m as (typeof STANDARD_FALLBACK_MODALITIES)[number],
                        ),
                    )
                    .map((mod) => (
                      <span
                        key={mod}
                        className="rounded border border-signalAmber/50 bg-obsidian/70 px-1.5 py-0.5 text-signalAmber"
                      >
                        {mod}
                      </span>
                    ))}
                </div>
              </div>
            </div>
          </section>
        )}

        {/* Interactive Swipe Diff Comparator */}
        <section>
          <div className="mb-2 flex items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[#CBD5E1]">
              <Layers className="h-3.5 w-3.5 text-signalCyan" />
              <span>Orbital Chip Comparator</span>
            </div>
            {chipPairs.length > 1 && (
              <div className="flex items-center gap-1">
                {chipPairs.map((pair, idx) => (
                  <button
                    key={`${pair.sensor}-${idx}`}
                    type="button"
                    onClick={() => setSelectedPairIdx(idx)}
                    className={`rounded border px-1.5 py-0.5 font-mono text-[9px] transition ${
                      idx === safePairIdx
                        ? "border-signalCyan bg-signalCyan/15 text-signalCyan"
                        : "border-hairline bg-obsidian text-textMuted hover:text-white"
                    }`}
                  >
                    {pair.sensor}
                  </button>
                ))}
              </div>
            )}
          </div>

          {!activePair ? (
            <div className="rounded border border-dashed border-hairline bg-obsidian/60 px-4 py-7 text-center">
              <div className="font-mono text-xs font-semibold text-signalAmber">
                NO_RECENT_PASS
              </div>
              <p className="mt-1 text-[11px] text-textMuted">
                No co-registered real satellite chip pair is available for {roi.roi_id} in the
                current bundle. Zero synthetic placeholder imagery is rendered.
              </p>
            </div>
          ) : (
            <div className="rounded border border-hairline bg-obsidian/80 p-2">
              {/* Band switcher showing ONLY present bands */}
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-1">
                  {availableBands.map((band) => (
                    <button
                      key={band}
                      type="button"
                      onClick={() => setSelectedBand(band)}
                      className={`rounded border px-2 py-0.5 font-mono text-[10px] font-semibold transition ${
                        selectedBand === band
                          ? "border-signalCyan bg-signalCyan/15 text-signalCyan"
                          : "border-hairline bg-panel text-textMuted hover:text-white"
                      }`}
                    >
                      {BAND_LABEL[band]}
                    </button>
                  ))}
                  {availableBands.length === 0 && (
                    <span className="font-mono text-[10px] text-signalAmber">
                      NO_OVERLAY_BANDS
                    </span>
                  )}
                </div>
                <span className="font-mono text-[9px] text-textMuted">
                  {activePair.sensor} · {activePair.latest_chip.gsd_m}m GSD
                </span>
              </div>

              {/* Viewport */}
              {latestImgRel ? (
                <div className="relative aspect-[16/10] w-full overflow-hidden rounded border border-hairline bg-[#06080B] select-none">
                  {/* Base image: previous when swiping, else latest/diff */}
                  <img
                    src={resolveArtifactUrl(canSwipeCompare && prevImgRel ? prevImgRel : latestImgRel)}
                    alt={`${roi.roi_id} ${selectedBand} base`}
                    className="absolute inset-0 h-full w-full object-contain"
                  />

                  {/* Top clipped image: latest */}
                  {canSwipeCompare && (
                    <>
                      <img
                        src={resolveArtifactUrl(latestImgRel)}
                        alt={`${roi.roi_id} ${selectedBand} latest`}
                        className="absolute inset-0 h-full w-full object-contain"
                        style={{
                          clipPath: `inset(0 ${100 - splitPct}% 0 0)`,
                        }}
                      />
                      {/* Smooth hairline divider */}
                      <div
                        className="pointer-events-none absolute top-0 bottom-0 w-px bg-signalCyan shadow-[0_0_6px_rgba(56,189,248,0.85)]"
                        style={{ left: `${splitPct}%` }}
                      >
                        <div className="absolute top-1/2 -left-2.5 flex h-5 w-5 -translate-y-1/2 items-center justify-center rounded-full border border-signalCyan bg-obsidian/95 font-mono text-[9px] text-signalCyan">
                          ↔
                        </div>
                      </div>
                      <input
                        type="range"
                        min={0}
                        max={100}
                        value={splitPct}
                        onChange={(e) => setSplitPct(Number(e.target.value))}
                        aria-label="Swipe diff comparator"
                        className="absolute inset-0 z-10 h-full w-full cursor-ew-resize opacity-0"
                      />
                      <span className="pointer-events-none absolute left-1.5 top-1.5 rounded border border-signalCyan/50 bg-obsidian/90 px-1.5 py-0.5 font-mono text-[9px] text-signalCyan">
                        T_k: {formatUtcShort(activePair.latest_chip.acquired_at_utc)}
                      </span>
                      <span className="pointer-events-none absolute right-1.5 top-1.5 rounded border border-hairline bg-obsidian/90 px-1.5 py-0.5 font-mono text-[9px] text-[#CBD5E1]">
                        T_k-1: {formatUtcShort(activePair.previous_chip.acquired_at_utc)}
                      </span>
                    </>
                  )}

                  {!canSwipeCompare && (
                    <span className="absolute left-1.5 top-1.5 rounded border border-hairline bg-obsidian/90 px-1.5 py-0.5 font-mono text-[9px] text-[#CBD5E1]">
                      {selectedBand === "diff"
                        ? "DELTA OVERLAY"
                        : `SINGLE_EPOCH · ${formatUtcShort(activePair.latest_chip.acquired_at_utc)}`}
                    </span>
                  )}
                </div>
              ) : (
                <div className="flex aspect-[16/10] w-full items-center justify-center rounded border border-dashed border-hairline bg-[#06080B] font-mono text-[10px] text-textMuted">
                  BAND_UNAVAILABLE_ON_LATEST_CHIP
                </div>
              )}

              {/* Pair metadata & hashes */}
              <div className="mt-2 space-y-1 font-mono text-[9px] text-textMuted">
                <div className="flex items-center justify-between gap-2">
                  <span
                    className={
                      activePair.pair_valid ? "text-signalEmerald" : "text-signalAmber"
                    }
                  >
                    {activePair.pair_valid ? "PAIR_VALID" : "PAIR_WARN"} ·{" "}
                    {activePair.geometry_match_note}
                  </span>
                  <span>
                    cloud{" "}
                    {activePair.latest_chip.cloud_fraction !== null
                      ? `${Math.round(activePair.latest_chip.cloud_fraction * 100)}%`
                      : "N/A"}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5">
                  <span title={activePair.previous_chip.sha256}>
                    prev: {activePair.previous_chip.sha256.slice(0, 10)}…
                  </span>
                  <span title={activePair.latest_chip.sha256}>
                    curr: {activePair.latest_chip.sha256.slice(0, 10)}…
                  </span>
                  {activePair.diff_sha256 && (
                    <span title={activePair.diff_sha256}>
                      diff: {activePair.diff_sha256.slice(0, 10)}…
                    </span>
                  )}
                </div>
              </div>
            </div>
          )}
        </section>

        {/* GeoJSON Detection Counts & Physical Scale Table */}
        <section>
          <div className="mb-2 flex items-center justify-between">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[#CBD5E1]">
              <Crosshair className="h-3.5 w-3.5 text-signalCyan" />
              <span>Physical Detections & Scale</span>
            </div>
            {detections && (
              <span className="font-mono text-[10px] text-textMuted">
                {detections.status} · {detections.physical_features.length} features
              </span>
            )}
          </div>

          {!detections || detections.physical_features.length === 0 ? (
            <div className="rounded border border-dashed border-hairline bg-obsidian/60 px-3 py-4 text-center font-mono text-[11px] text-textMuted">
              NO_DETECTION_FEATURES — awaiting verified pass detections for this ROI.
            </div>
          ) : (
            <div className="space-y-2">
              {Object.keys(detections.summary_counts).length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {Object.entries(detections.summary_counts).map(([k, v]) => (
                    <span
                      key={k}
                      className="rounded border border-hairline bg-obsidian px-2 py-0.5 font-mono text-[10px] text-[#CBD5E1]"
                    >
                      {k}: <span className="font-semibold text-white">{v}</span>
                    </span>
                  ))}
                </div>
              )}
              <div className="overflow-x-auto rounded border border-hairline bg-obsidian/80">
                <table className="w-full border-collapse text-left font-mono text-[10px]">
                  <thead className="border-b border-hairline bg-panelAlt/70 text-[9px] uppercase tracking-wider text-textMuted">
                    <tr>
                      <th className="px-2 py-1.5">Channel / Detector</th>
                      <th className="px-2 py-1.5 text-right">Value</th>
                      <th className="px-2 py-1.5 text-right">Z</th>
                      <th className="px-2 py-1.5">Conf</th>
                      <th className="px-2 py-1.5">Provenance</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-hairline/70">
                    {detections.physical_features.map((feat) => (
                      <tr key={feat.feature_id} className="align-top hover:bg-panelAlt/40">
                        <td className="px-2 py-1.5">
                          <div className="font-semibold text-white">
                            {feat.observable_channel}
                          </div>
                          <div className="text-[9px] text-textMuted">{feat.detector_name}</div>
                          <div className="mt-0.5 text-[9px] leading-snug text-[#94A3B8]">
                            {feat.physical_scale_note}
                          </div>
                        </td>
                        <td className="whitespace-nowrap px-2 py-1.5 text-right text-[#E5EDF5]">
                          {feat.value.toLocaleString(undefined, { maximumFractionDigits: 3 })}{" "}
                          <span className="text-textMuted">{feat.unit}</span>
                        </td>
                        <td
                          className={`whitespace-nowrap px-2 py-1.5 text-right ${
                            feat.z_score !== null && Math.abs(feat.z_score) >= 2
                              ? "text-signalAmber"
                              : "text-[#CBD5E1]"
                          }`}
                        >
                          {feat.z_score !== null
                            ? `${feat.z_score >= 0 ? "+" : ""}${feat.z_score.toFixed(2)}`
                            : "—"}
                        </td>
                        <td className="whitespace-nowrap px-2 py-1.5">
                          <span
                            className={`rounded border px-1 py-0.5 text-[8px] font-semibold ${CONFIDENCE_STYLE[feat.confidence]}`}
                          >
                            {feat.confidence}
                          </span>
                        </td>
                        <td className="whitespace-nowrap px-2 py-1.5 text-[9px] text-textMuted">
                          <div>T_v {formatUtcShort(feat.acquired_at_utc).slice(5, 16)}</div>
                          <div>T_k {formatUtcShort(feat.published_at_utc).slice(5, 16)}</div>
                          <div title={`${feat.source_sha256} :: ${feat.locator}`}>
                            {feat.source_sha256.slice(0, 8)}… · {feat.locator.slice(0, 14)}
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </section>

        {/* Prediction vs. Reality ACI Card */}
        <section>
          <div className="mb-2 flex items-center justify-between">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[#CBD5E1]">
              <Activity className="h-3.5 w-3.5 text-signalCyan" />
              <span>Prediction vs. Reality (ACI)</span>
            </div>
            {surpriseEvent && (
              <span className="font-mono text-[10px] text-textMuted">
                max|S| {surpriseEvent.max_abs_surprise.toFixed(2)}
              </span>
            )}
          </div>

          {!surpriseEvent || surpriseEvent.channels.length === 0 ? (
            <div className="rounded border border-dashed border-hairline bg-obsidian/60 px-3 py-4 text-center font-mono text-[11px] text-textMuted">
              NO_SURPRISE_EVENT — awaiting pre-overpass forecast pairing.
            </div>
          ) : (
            <div className="space-y-2">
              {surpriseEvent.channels.map((ch) => (
                <AcGaugeBar key={ch.channel} ch={ch} />
              ))}
              <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-[9px] text-textMuted">
                <span>
                  <span className="text-signalCyan">│</span> y_hat ·{" "}
                  <span className="text-[#64748B]">│</span> persistence ·{" "}
                  <span className="text-signalEmerald">◆</span> y_obs (in-band) ·{" "}
                  <span className="text-signalCrimson">◆</span> out-of-band
                </span>
                <span>pred {formatUtcShort(surpriseEvent.predicted_at_utc).slice(5, 16)}Z</span>
              </div>
            </div>
          )}
        </section>

        {/* Evidence & Contradiction Panel */}
        {surpriseEvent && (
          <section>
            <div className="mb-2 flex items-center justify-between">
              <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[#CBD5E1]">
                <Scale className="h-3.5 w-3.5 text-signalAmber" />
                <span>Evidence & Contradictions</span>
              </div>
              <span
                className={`rounded border px-1.5 py-0.5 font-mono text-[9px] font-semibold ${RELATION_STYLE[surpriseEvent.relation]}`}
              >
                {surpriseEvent.relation}
              </span>
            </div>

            <div className="mb-2 grid grid-cols-2 gap-2 font-mono text-[10px]">
              <div className="rounded border border-hairline bg-obsidian/80 px-2.5 py-1.5">
                <div className="text-[9px] uppercase text-textMuted">Anti-Echo Clusters</div>
                <div className="mt-0.5 text-sm font-semibold text-white">
                  {surpriseEvent.anti_echo_cluster_count}
                </div>
              </div>
              <div className="rounded border border-hairline bg-obsidian/80 px-2.5 py-1.5">
                <div className="text-[9px] uppercase text-textMuted">Contradiction H</div>
                <div
                  className={`mt-0.5 text-sm font-semibold ${
                    surpriseEvent.contradiction_entropy_h >= 0.6
                      ? "text-signalAmber"
                      : "text-signalCyan"
                  }`}
                >
                  {surpriseEvent.contradiction_entropy_h.toFixed(3)} bits
                </div>
              </div>
            </div>

            {surpriseEvent.evidence.length === 0 ? (
              <div className="rounded border border-dashed border-hairline bg-obsidian/60 px-3 py-3 text-center font-mono text-[10px] text-textMuted">
                NO_QUOTE_CITATIONS_ATTACHED
              </div>
            ) : (
              <div className="space-y-2">
                {surpriseEvent.evidence.map((ev) => (
                  <article
                    key={ev.evidence_id}
                    className="rounded border border-hairline bg-obsidian/80 p-2.5"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <span className="font-mono text-[9px] font-semibold uppercase text-signalCyan">
                            {ev.source}
                          </span>
                          <span
                            className={`rounded border px-1 py-0.2 font-mono text-[8px] font-semibold ${RELATION_STYLE[ev.direction]}`}
                          >
                            {ev.direction}
                          </span>
                        </div>
                        <div className="mt-0.5 text-[11px] font-medium leading-snug text-white">
                          {ev.title}
                        </div>
                      </div>
                      {ev.url && (
                        <a
                          href={ev.url}
                          target="_blank"
                          rel="noreferrer"
                          className="shrink-0 rounded border border-hairline bg-panel p-1 text-textMuted hover:border-signalCyan/40 hover:text-signalCyan"
                          title="Open source citation"
                        >
                          <ExternalLink className="h-3 w-3" />
                        </a>
                      )}
                    </div>
                    <blockquote className="mt-1.5 border-l-2 border-hairline pl-2 text-[11px] italic leading-snug text-[#CBD5E1]">
                      “{ev.verbatim_quote}”
                    </blockquote>
                    <div className="mt-1.5 flex flex-wrap items-center gap-x-2.5 gap-y-0.5 font-mono text-[9px] text-textMuted">
                      <span>T_v {formatUtcShort(ev.valid_at_utc).slice(0, 16)}Z</span>
                      <span>T_k {formatUtcShort(ev.published_at_utc).slice(0, 16)}Z</span>
                      <span title={`${ev.artifact_sha256} :: ${ev.locator}`}>
                        sha:{ev.artifact_sha256.slice(0, 8)}…
                      </span>
                    </div>
                  </article>
                ))}
              </div>
            )}
          </section>
        )}

        {/* HypothesisDossier Viewer */}
        {surpriseEvent?.dossier && (
          <section className="rounded border border-hairline bg-obsidian/80 p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wider text-[#CBD5E1]">
                <FileText className="h-3.5 w-3.5 text-signalCyan" />
                <span>Hypothesis Dossier</span>
              </div>
              <span
                className={`flex items-center gap-1 rounded border px-1.5 py-0.5 font-mono text-[9px] font-semibold ${
                  surpriseEvent.dossier.badge === "LLM_VERIFIED"
                    ? "border-signalEmerald/50 bg-signalEmerald/10 text-signalEmerald"
                    : "border-signalCyan/50 bg-signalCyan/10 text-signalCyan"
                }`}
              >
                {surpriseEvent.dossier.badge === "LLM_VERIFIED" ? (
                  <CheckCircle2 className="h-3 w-3" />
                ) : (
                  <AlertTriangle className="h-3 w-3" />
                )}
                {surpriseEvent.dossier.badge}
              </span>
            </div>

            <p className="mt-2 text-[11px] leading-relaxed text-[#E5EDF5]">
              {surpriseEvent.dossier.summary}
            </p>

            {surpriseEvent.dossier.key_findings.length > 0 && (
              <div className="mt-2.5">
                <div className="font-mono text-[9px] uppercase tracking-wider text-textMuted">
                  Key Findings
                </div>
                <ul className="mt-1 space-y-1 text-[11px] text-[#CBD5E1]">
                  {surpriseEvent.dossier.key_findings.map((finding, idx) => (
                    <li key={idx} className="flex gap-1.5">
                      <span className="font-mono text-signalCyan">›</span>
                      <span>{finding}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {surpriseEvent.dossier.contradictions.length > 0 && (
              <div className="mt-2.5">
                <div className="font-mono text-[9px] uppercase tracking-wider text-signalAmber">
                  Contradictions
                </div>
                <ul className="mt-1 space-y-1 text-[11px] text-signalAmber/90">
                  {surpriseEvent.dossier.contradictions.map((c, idx) => (
                    <li key={idx} className="flex gap-1.5">
                      <span className="font-mono text-signalAmber">!</span>
                      <span>{c}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 border-t border-hairline/70 pt-2 font-mono text-[9px] text-textMuted">
              <span>
                {surpriseEvent.dossier.model_name
                  ? `model: ${surpriseEvent.dossier.model_name}`
                  : "deterministic template"}
              </span>
              <span>
                rej {(surpriseEvent.dossier.grounding_rejection_rate * 100).toFixed(1)}% ·{" "}
                <span title={surpriseEvent.dossier.sha256}>
                  sha:{surpriseEvent.dossier.sha256.slice(0, 8)}…
                </span>
              </span>
            </div>
          </section>
        )}
      </div>
    </aside>
  );
}
