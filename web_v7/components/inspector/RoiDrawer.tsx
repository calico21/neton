"use client";

/* eslint-disable @next/next/no-img-element */

import { useEffect, useMemo, useState } from "react";
import { ExternalLink, X, Zap } from "lucide-react";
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

type ComparatorTab = "auto" | "rgb" | "swir" | "diff" | "sar_vv";

const COMP_TABS: Array<{ id: ComparatorTab; label: string }> = [
  { id: "auto", label: "Auto" },
  { id: "rgb", label: "RGB" },
  { id: "swir", label: "SWIR" },
  { id: "diff", label: "DIFF" },
  { id: "sar_vv", label: "SAR" },
];

const RELATION_TEXT: Record<AssertionRelation, { label: string; cls: string }> = {
  CORROBORATES: { label: "Corroborates", cls: "text-ok" },
  CONTRADICTS: { label: "Contradicts", cls: "text-crit" },
  NEUTRAL: { label: "Neutral", cls: "text-inkMuted" },
};

const CONFIDENCE_TEXT: Record<PhysicalFeatureRecord["confidence"], string> = {
  HIGH: "text-ok",
  MEDIUM: "text-accent",
  LOW: "text-warn",
  OCCLUDED: "text-crit",
};

function AcGaugeRow({ ch }: { ch: ChannelPrediction }) {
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
  const obsInside = ch.y_obs !== null && ch.y_obs >= ch.aci_low && ch.y_obs <= ch.aci_high;

  return (
    <div className="py-2.5">
      <div className="flex items-baseline justify-between gap-2">
        <span className="text-[12px] font-medium text-ink">{ch.channel}</span>
        {ch.surprise_score !== null ? (
          <span
            className={`font-mono text-[11px] tabular-nums ${
              Math.abs(ch.surprise_score) >= 2.0
                ? "text-crit"
                : Math.abs(ch.surprise_score) >= 1.0
                  ? "text-warn"
                  : "text-ok"
            }`}
          >
            S {ch.surprise_score >= 0 ? "+" : ""}
            {ch.surprise_score.toFixed(2)}
          </span>
        ) : (
          <span className="font-mono text-[10px] text-inkDim">Pre-pass</span>
        )}
      </div>

      {/* Flat horizontal ACI range track */}
      <div className="relative mt-2 h-3 w-full bg-elevated">
        <div
          className="absolute inset-y-0.5 bg-accent/25"
          style={{ left: `${bandLeft}%`, width: `${Math.max(1.5, bandRight - bandLeft)}%` }}
          title={`ACI [${ch.aci_low.toFixed(3)}, ${ch.aci_high.toFixed(3)}]`}
        />
        <div
          className="absolute inset-y-0 w-px bg-inkDim"
          style={{ left: `${persistPct}%` }}
          title={`Persistence: ${ch.persistence_y_hat.toFixed(3)}`}
        />
        <div
          className="absolute inset-y-0 w-[2px] bg-accent"
          style={{ left: `${yHatPct}%` }}
          title={`Model forecast: ${ch.y_hat.toFixed(3)}`}
        />
        {obsPct !== null && (
          <div
            className={`absolute top-1/2 h-2 w-2 -translate-x-1/2 -translate-y-1/2 rounded-full ${
              obsInside ? "bg-ok" : "bg-crit"
            }`}
            style={{ left: `${obsPct}%` }}
            title={`Observed: ${ch.y_obs?.toFixed(3)}`}
          />
        )}
      </div>

      <div className="mt-1.5 flex flex-wrap items-center justify-between gap-x-3 gap-y-0.5 font-mono text-[10px] tabular-nums text-inkMuted">
        <span>
          <span className="text-inkDim">ŷ </span>
          <span className="text-accent">{ch.y_hat.toFixed(3)}</span>
          <span className="mx-1.5 text-inkDim">·</span>
          <span className="text-inkDim">obs </span>
          <span className={ch.y_obs === null ? "text-inkDim" : obsInside ? "text-ok" : "text-crit"}>
            {ch.y_obs !== null ? ch.y_obs.toFixed(3) : "—"}
          </span>
          <span className="mx-1.5 text-inkDim">·</span>
          <span className="text-inkDim">ν </span>
          <span className="text-ink">
            {ch.nu_residual !== null
              ? `${ch.nu_residual >= 0 ? "+" : ""}${ch.nu_residual.toFixed(3)}`
              : "—"}
          </span>
        </span>
        <span className="text-inkDim">
          [{ch.aci_low.toFixed(2)}, {ch.aci_high.toFixed(2)}]
        </span>
      </div>
    </div>
  );
}

interface ResolvedComparator {
  pair: ChipPair;
  bandLabel: string;
  prevRel: string | null;
  latestRel: string | null;
  canSwipe: boolean;
  prevLabel: string;
  latestLabel: string;
  note: string;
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
  const [tab, setTab] = useState<ComparatorTab>("auto");
  const [splitPct, setSplitPct] = useState(50);
  const [expandedProv, setExpandedProv] = useState<string | null>(null);
  const [showFullDossierSha, setShowFullDossierSha] = useState(false);

  useEffect(() => {
    setTab("auto");
    setSplitPct(50);
    setExpandedProv(null);
    setShowFullDossierSha(false);
  }, [roi.roi_id]);

  // Which comparator tabs have actual imagery across ANY pair for this ROI
  const tabAvailability = useMemo(() => {
    const avail = new Set<ComparatorTab>();
    if (chipPairs.length > 0) avail.add("auto");
    for (const pair of chipPairs) {
      if (pair.latest_chip.overlay_paths.rgb || pair.previous_chip.overlay_paths.rgb) {
        avail.add("rgb");
      }
      if (pair.latest_chip.overlay_paths.swir || pair.previous_chip.overlay_paths.swir) {
        avail.add("swir");
      }
      if (pair.latest_chip.overlay_paths.sar_vv || pair.previous_chip.overlay_paths.sar_vv) {
        avail.add("sar_vv");
      }
      if (
        pair.diff_overlay_path ||
        pair.latest_chip.overlay_paths.diff ||
        pair.previous_chip.overlay_paths.diff
      ) {
        avail.add("diff");
      }
    }
    return avail;
  }, [chipPairs]);

  const resolved: ResolvedComparator | null = useMemo(() => {
    if (chipPairs.length === 0) return null;
    const opticalPair = chipPairs.find((p) => p.sensor !== "SAR_C") ?? null;
    const sarPair = chipPairs.find((p) => p.sensor === "SAR_C") ?? null;

    if (tab === "auto") {
      // Clear optical first; if occluded and SAR exists, use SAR; else fall back to optical SWIR/RGB
      if (opticalPair && !opticalPair.optical_occluded && opticalPair.latest_chip.overlay_paths.rgb) {
        return {
          pair: opticalPair,
          bandLabel: "Auto · RGB",
          prevRel: opticalPair.previous_chip.overlay_paths.rgb ?? null,
          latestRel: opticalPair.latest_chip.overlay_paths.rgb,
          canSwipe: Boolean(opticalPair.previous_chip.overlay_paths.rgb),
          prevLabel: `T_t−1  ${formatUtcShort(opticalPair.previous_chip.acquired_at_utc).slice(0, 10)}`,
          latestLabel: `T_t  ${formatUtcShort(opticalPair.latest_chip.acquired_at_utc).slice(0, 10)}`,
          note: "Clear optical capture prioritized",
        };
      }
      if (sarPair && sarPair.latest_chip.overlay_paths.sar_vv) {
        return {
          pair: sarPair,
          bandLabel: "Auto · SAR VV",
          prevRel: sarPair.previous_chip.overlay_paths.sar_vv ?? null,
          latestRel: sarPair.latest_chip.overlay_paths.sar_vv,
          canSwipe: Boolean(sarPair.previous_chip.overlay_paths.sar_vv),
          prevLabel: `T_t−1  ${formatUtcShort(sarPair.previous_chip.acquired_at_utc).slice(0, 10)}`,
          latestLabel: `T_t  ${formatUtcShort(sarPair.latest_chip.acquired_at_utc).slice(0, 10)}`,
          note: opticalPair?.optical_occluded
            ? "Optical occluded — showing cloud-piercing SAR"
            : "SAR capture active",
        };
      }
      if (opticalPair) {
        const latestCloudy = opticalPair.optical_occluded;
        const prevClear = !opticalPair.previous_chip.optical_occluded && Boolean(opticalPair.previous_chip.overlay_paths.rgb);
        if (latestCloudy && prevClear) {
          // Compare previous clear RGB (left/top) against latest SWIR/RGB so user sees actual ground
          const band = opticalPair.latest_chip.overlay_paths.swir ? "swir" : "rgb";
          return {
            pair: opticalPair,
            bandLabel: `Auto · Clear vs ${band.toUpperCase()}`,
            prevRel: opticalPair.previous_chip.overlay_paths.rgb ?? null,
            latestRel: opticalPair.latest_chip.overlay_paths[band] ?? null,
            canSwipe: Boolean(opticalPair.previous_chip.overlay_paths.rgb && opticalPair.latest_chip.overlay_paths[band]),
            prevLabel: `Clear  ${formatUtcShort(opticalPair.previous_chip.acquired_at_utc).slice(0, 10)}`,
            latestLabel: `${band.toUpperCase()}  ${formatUtcShort(opticalPair.latest_chip.acquired_at_utc).slice(0, 10)}`,
            note: "Latest optical cloudy — paired with prior clear RGB",
          };
        }
        const fallbackBand = opticalPair.latest_chip.overlay_paths.swir
          ? "swir"
          : opticalPair.latest_chip.overlay_paths.rgb
            ? "rgb"
            : null;
        if (fallbackBand) {
          return {
            pair: opticalPair,
            bandLabel: `Auto · ${fallbackBand.toUpperCase()}`,
            prevRel: opticalPair.previous_chip.overlay_paths[fallbackBand] ?? null,
            latestRel: opticalPair.latest_chip.overlay_paths[fallbackBand] ?? null,
            canSwipe: Boolean(opticalPair.previous_chip.overlay_paths[fallbackBand]),
            prevLabel: `T_t−1  ${formatUtcShort(opticalPair.previous_chip.acquired_at_utc).slice(0, 10)}`,
            latestLabel: `T_t  ${formatUtcShort(opticalPair.latest_chip.acquired_at_utc).slice(0, 10)}`,
            note: opticalPair.latest_chip.fallback_reason || "Fallback channel selected",
          };
        }
      }
      return null;
    }

    if (tab === "diff") {
      const pair =
        chipPairs.find((p) => p.sensor === "SAR_C" && p.diff_overlay_path && opticalPair?.optical_occluded) ??
        chipPairs.find((p) => p.diff_overlay_path || p.latest_chip.overlay_paths.diff) ??
        chipPairs[0];
      const diffRel =
        pair.diff_overlay_path ??
        pair.latest_chip.overlay_paths.diff ??
        pair.previous_chip.overlay_paths.diff ??
        null;
      return {
        pair,
        bandLabel: `DIFF · ${pair.sensor}`,
        prevRel: null,
        latestRel: diffRel,
        canSwipe: false,
        prevLabel: "",
        latestLabel: `Delta  ${formatUtcShort(pair.latest_chip.acquired_at_utc).slice(0, 10)}`,
        note: pair.geometry_match_note,
      };
    }

    const pair =
      chipPairs.find((p) => p.latest_chip.overlay_paths[tab] || p.previous_chip.overlay_paths[tab]) ??
      null;
    if (!pair) return null;
    const prevRel = pair.previous_chip.overlay_paths[tab] ?? null;
    const latestRel = pair.latest_chip.overlay_paths[tab] ?? null;
    return {
      pair,
      bandLabel: tab.toUpperCase(),
      prevRel,
      latestRel,
      canSwipe: Boolean(prevRel && latestRel),
      prevLabel: `T_t−1  ${formatUtcShort(pair.previous_chip.acquired_at_utc).slice(0, 10)}`,
      latestLabel: `T_t  ${formatUtcShort(pair.latest_chip.acquired_at_utc).slice(0, 10)}`,
      note: pair.geometry_match_note,
    };
  }, [chipPairs, tab]);

  const opticalOccluded =
    Boolean(detections?.optical_occluded) ||
    chipPairs.some((p) => p.sensor !== "SAR_C" && (p.optical_occluded || p.latest_chip.optical_occluded));

  const latestOpticalCloudPct = useMemo(() => {
    const opt = chipPairs.find((p) => p.sensor !== "SAR_C");
    if (!opt || opt.latest_chip.cloud_fraction === null) return null;
    return Math.round(opt.latest_chip.cloud_fraction * 100);
  }, [chipPairs]);

  const shockTargetNode = roi.linked_node_ids[0] || roi.roi_id;

  return (
    <aside className="flex h-full w-full flex-col bg-surface text-ink">
      {/* Dossier Header */}
      <header className="border-b border-rule px-5 py-4">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h2 className="text-[18px] font-medium leading-tight tracking-[-0.01em] text-ink">
              {roi.name}
            </h2>
            <p className="mt-1 font-mono text-[11px] tabular-nums text-inkMuted">
              {roi.category.replace("_", " ")} · {roi.country} ·{" "}
              {roi.lat.toFixed(4)}°, {roi.lon.toFixed(4)}°
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close inspector"
            className="p-1 text-inkDim transition-colors hover:text-ink"
          >
            <X className="h-4 w-4" strokeWidth={1.5} />
          </button>
        </div>

        <div className="mt-3 flex flex-wrap items-center gap-3">
          <button
            type="button"
            onClick={() => onInjectShock(shockTargetNode)}
            className="inline-flex items-center gap-1.5 rounded-[3px] border border-rule bg-elevated px-2.5 py-1 text-[11px] font-medium text-ink transition-colors hover:border-crit hover:text-crit"
          >
            <Zap className="h-3 w-3" strokeWidth={1.5} />
            <span>Simulate −50% shock</span>
          </button>

          {nextPass && (
            <button
              type="button"
              onClick={() => onSelectSatellite(nextPass.norad_id)}
              className="text-[11px] text-inkMuted transition-colors hover:text-accent"
            >
              Next pass: <span className="font-mono text-ink">{nextPass.satellite_name}</span>
              <span
                className={`ml-1.5 font-mono text-[10px] ${
                  nextPass.recommended_modality === "FORCE_SAR_S5P" ? "text-warn" : "text-ok"
                }`}
              >
                {nextPass.recommended_modality === "FORCE_SAR_S5P" ? "SAR" : "Optical"}
              </span>
            </button>
          )}
        </div>
      </header>

      <div className="flex-1 overflow-y-auto">
        {/* Discreet Cloud Notice (2px left rule, zero yellow box) */}
        {opticalOccluded && (
          <div className="border-b border-rule px-5 py-3">
            <div className="border-l-2 border-warn pl-3 text-[12px] leading-snug text-inkMuted">
              <span className="font-medium text-warn">
                Cloud cover{latestOpticalCloudPct !== null ? ` (${latestOpticalCloudPct}%)` : ""}
              </span>
              {" — "}
              latest optical scene is obscured. Auto mode prioritizes prior clear imagery or cloud-piercing SAR.
            </div>
          </div>
        )}

        {/* Full-Width Swipe Comparator */}
        <section className="border-b border-rule">
          <div className="flex items-center justify-between border-b border-ruleSubtle px-5">
            <div className="flex items-center gap-4">
              {COMP_TABS.map((t) => {
                const enabled = tabAvailability.has(t.id);
                const active = tab === t.id;
                return (
                  <button
                    key={t.id}
                    type="button"
                    disabled={!enabled}
                    onClick={() => {
                      setTab(t.id);
                      setSplitPct(50);
                    }}
                    className={`relative py-2.5 font-mono text-[11px] transition-colors ${
                      !enabled
                        ? "cursor-not-allowed text-inkDim/50"
                        : active
                          ? "text-ink"
                          : "text-inkMuted hover:text-ink"
                    }`}
                  >
                    {t.label}
                    {active && enabled && (
                      <span className="absolute inset-x-0 bottom-[-1px] h-[1.5px] bg-accent" />
                    )}
                  </button>
                );
              })}
            </div>
            {resolved && (
              <span className="font-mono text-[10px] tabular-nums text-inkDim">
                {resolved.pair.sensor} · {resolved.pair.latest_chip.gsd_m} m GSD
              </span>
            )}
          </div>

          {!resolved || !resolved.latestRel ? (
            <div className="px-5 py-10 text-center text-[12px] text-inkDim">
              No co-registered satellite chip pair available for {roi.roi_id} in the current bundle.
            </div>
          ) : (
            <div>
              <div className="relative aspect-[16/10] w-full overflow-hidden bg-canvas select-none">
                <img
                  src={resolveArtifactUrl(
                    resolved.canSwipe && resolved.prevRel ? resolved.prevRel : resolved.latestRel,
                  )}
                  alt={`${roi.name} previous`}
                  className="absolute inset-0 h-full w-full object-cover"
                />

                {resolved.canSwipe && (
                  <>
                    <img
                      src={resolveArtifactUrl(resolved.latestRel)}
                      alt={`${roi.name} latest`}
                      className="absolute inset-0 h-full w-full object-cover"
                      style={{ clipPath: `inset(0 ${100 - splitPct}% 0 0)` }}
                    />
                    <div
                      className="pointer-events-none absolute inset-y-0 w-px bg-ink"
                      style={{ left: `${splitPct}%` }}
                    >
                      <div className="absolute left-1/2 top-1/2 h-6 w-3 -translate-x-1/2 -translate-y-1/2 rounded-[1px] border border-ink/80 bg-canvas/90" />
                    </div>
                    <input
                      type="range"
                      min={0}
                      max={100}
                      value={splitPct}
                      onChange={(e) => setSplitPct(Number(e.target.value))}
                      aria-label="Compare before and after imagery"
                      className="absolute inset-0 z-10 h-full w-full cursor-ew-resize opacity-0"
                    />
                    <span className="pointer-events-none absolute bottom-2 left-2 bg-canvas/80 px-1.5 py-0.5 font-mono text-[10px] tabular-nums text-ink">
                      {resolved.latestLabel}
                    </span>
                    <span className="pointer-events-none absolute bottom-2 right-2 bg-canvas/80 px-1.5 py-0.5 font-mono text-[10px] tabular-nums text-inkMuted">
                      {resolved.prevLabel}
                    </span>
                  </>
                )}

                {!resolved.canSwipe && (
                  <span className="absolute bottom-2 left-2 bg-canvas/80 px-1.5 py-0.5 font-mono text-[10px] tabular-nums text-ink">
                    {resolved.latestLabel}
                  </span>
                )}
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 px-5 py-2 font-mono text-[10px] text-inkDim">
                <span>{resolved.bandLabel} · {resolved.note}</span>
                <span className="tabular-nums">
                  {resolved.pair.latest_chip.cloud_fraction !== null
                    ? `Cloud ${Math.round(resolved.pair.latest_chip.cloud_fraction * 100)}%`
                    : "All-weather"}
                </span>
              </div>
            </div>
          )}
        </section>

        {/* Physical Detections & Metrics Table (1px horizontal rules) */}
        <section className="border-b border-rule px-5 py-4">
          <div className="mb-2 flex items-baseline justify-between">
            <h3 className="text-[12px] font-medium text-ink">Detections & metrics</h3>
            {detections && (
              <span className="font-mono text-[10px] tabular-nums text-inkDim">
                {detections.physical_features.length} features
              </span>
            )}
          </div>

          {!detections || detections.physical_features.length === 0 ? (
            <p className="py-3 text-[12px] text-inkDim">
              No verified detection features attached for this ROI yet.
            </p>
          ) : (
            <table className="w-full border-collapse text-left">
              <thead>
                <tr className="border-b border-rule text-[11px] font-normal text-inkDim">
                  <th className="py-1.5 pr-2 font-normal">Observable</th>
                  <th className="py-1.5 px-2 text-right font-normal">Value</th>
                  <th className="py-1.5 px-2 text-right font-normal">z</th>
                  <th className="py-1.5 pl-2 text-right font-normal">Conf</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-ruleSubtle">
                {detections.physical_features.map((feat) => {
                  const isOpen = expandedProv === feat.feature_id;
                  return (
                    <tr
                      key={feat.feature_id}
                      onClick={() => setExpandedProv(isOpen ? null : feat.feature_id)}
                      className="cursor-pointer align-top transition-colors hover:bg-elevated/60"
                    >
                      <td className="py-2 pr-2">
                        <div className="text-[12px] text-ink">{feat.observable_channel}</div>
                        <div className="text-[10px] text-inkDim">{feat.detector_name}</div>
                        {isOpen && (
                          <div className="mt-1.5 space-y-0.5 font-mono text-[10px] tabular-nums text-inkMuted">
                            <div className="text-inkDim">{feat.physical_scale_note}</div>
                            <div>T_v {formatUtcShort(feat.acquired_at_utc)}</div>
                            <div>T_k {formatUtcShort(feat.published_at_utc)}</div>
                            <div className="break-all text-inkDim">
                              {feat.source_sha256}
                            </div>
                            <div className="text-inkDim">{feat.locator}</div>
                          </div>
                        )}
                      </td>
                      <td className="whitespace-nowrap py-2 px-2 text-right font-mono text-[11px] tabular-nums text-ink">
                        {feat.value.toLocaleString("en-US", { maximumFractionDigits: 3 })}
                        <span className="ml-1 text-[10px] text-inkDim">{feat.unit}</span>
                      </td>
                      <td
                        className={`whitespace-nowrap py-2 px-2 text-right font-mono text-[11px] tabular-nums ${
                          feat.z_score !== null && Math.abs(feat.z_score) >= 2
                            ? "text-warn"
                            : "text-inkMuted"
                        }`}
                      >
                        {feat.z_score !== null
                          ? `${feat.z_score >= 0 ? "+" : ""}${feat.z_score.toFixed(2)}`
                          : "—"}
                      </td>
                      <td
                        className={`whitespace-nowrap py-2 pl-2 text-right font-mono text-[10px] ${CONFIDENCE_TEXT[feat.confidence]}`}
                      >
                        {feat.confidence.toLowerCase()}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
          <div className="mt-2 font-mono text-[10px] text-inkDim">
            Click any row to inspect full SHA-256 provenance and bitemporal stamps.
          </div>
        </section>

        {/* Prediction vs Reality (ACI) */}
        <section className="border-b border-rule px-5 py-4">
          <div className="mb-1 flex items-baseline justify-between">
            <h3 className="text-[12px] font-medium text-ink">Forecast vs observed (ACI)</h3>
            {surpriseEvent && (
              <span className="font-mono text-[10px] tabular-nums text-inkMuted">
                max |S| {surpriseEvent.max_abs_surprise.toFixed(2)}
              </span>
            )}
          </div>

          {!surpriseEvent || surpriseEvent.channels.length === 0 ? (
            <p className="py-3 text-[12px] text-inkDim">
              Awaiting pre-overpass forecast pairing for this ROI.
            </p>
          ) : (
            <div className="divide-y divide-ruleSubtle">
              {surpriseEvent.channels.map((ch) => (
                <AcGaugeRow key={ch.channel} ch={ch} />
              ))}
            </div>
          )}
        </section>

        {/* Evidence & Contradictions */}
        {surpriseEvent && (
          <section className="border-b border-rule px-5 py-4">
            <div className="mb-3 flex items-baseline justify-between">
              <h3 className="text-[12px] font-medium text-ink">Evidence & contradictions</h3>
              <span className={`font-mono text-[10px] ${RELATION_TEXT[surpriseEvent.relation].cls}`}>
                {RELATION_TEXT[surpriseEvent.relation].label}
              </span>
            </div>

            <div className="mb-3 flex items-center gap-6 font-mono text-[11px] tabular-nums text-inkMuted">
              <span>
                <span className="text-inkDim">Clusters </span>
                <span className="text-ink">{surpriseEvent.anti_echo_cluster_count}</span>
              </span>
              <span>
                <span className="text-inkDim">Entropy H </span>
                <span className={surpriseEvent.contradiction_entropy_h >= 0.6 ? "text-warn" : "text-ink"}>
                  {surpriseEvent.contradiction_entropy_h.toFixed(3)} bits
                </span>
              </span>
            </div>

            {surpriseEvent.evidence.length === 0 ? (
              <p className="text-[12px] text-inkDim">No quote citations attached.</p>
            ) : (
              <div className="divide-y divide-ruleSubtle">
                {surpriseEvent.evidence.map((ev) => (
                  <article key={ev.evidence_id} className="py-3 first:pt-0 last:pb-0">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 font-mono text-[10px]">
                          <span className="text-inkMuted">{ev.source}</span>
                          <span className={RELATION_TEXT[ev.direction].cls}>
                            {RELATION_TEXT[ev.direction].label}
                          </span>
                        </div>
                        <div className="mt-0.5 text-[12px] font-medium leading-snug text-ink">
                          {ev.title}
                        </div>
                      </div>
                      {ev.url && (
                        <a
                          href={ev.url}
                          target="_blank"
                          rel="noreferrer"
                          className="shrink-0 p-1 text-inkDim transition-colors hover:text-accent"
                          title="Open source"
                        >
                          <ExternalLink className="h-3.5 w-3.5" strokeWidth={1.5} />
                        </a>
                      )}
                    </div>
                    <blockquote className="mt-1.5 border-l-2 border-rule pl-2.5 text-[12px] leading-relaxed text-inkMuted">
                      “{ev.verbatim_quote}”
                    </blockquote>
                    <div className="mt-1.5 font-mono text-[10px] tabular-nums text-inkDim">
                      T_v {formatUtcShort(ev.valid_at_utc).slice(0, 16)} · T_k{" "}
                      {formatUtcShort(ev.published_at_utc).slice(0, 16)} ·{" "}
                      {ev.artifact_sha256.slice(0, 10)}
                    </div>
                  </article>
                ))}
              </div>
            )}
          </section>
        )}

        {/* Hypothesis Dossier */}
        {surpriseEvent?.dossier && (
          <section className="px-5 py-4">
            <div className="mb-2 flex items-baseline justify-between gap-2">
              <h3 className="text-[12px] font-medium text-ink">Hypothesis dossier</h3>
              <span
                className={`font-mono text-[10px] ${
                  surpriseEvent.dossier.badge === "LLM_VERIFIED" ? "text-ok" : "text-inkMuted"
                }`}
              >
                {surpriseEvent.dossier.badge === "LLM_VERIFIED"
                  ? "LLM verified"
                  : "Deterministic template"}
              </span>
            </div>

            <p className="text-[12px] leading-relaxed text-inkMuted">
              {surpriseEvent.dossier.summary}
            </p>

            {surpriseEvent.dossier.key_findings.length > 0 && (
              <ul className="mt-3 space-y-1.5 text-[12px] text-ink">
                {surpriseEvent.dossier.key_findings.map((finding, idx) => (
                  <li key={idx} className="flex gap-2">
                    <span className="font-mono text-inkDim">—</span>
                    <span className="leading-snug text-inkMuted">{finding}</span>
                  </li>
                ))}
              </ul>
            )}

            {surpriseEvent.dossier.contradictions.length > 0 && (
              <ul className="mt-3 space-y-1.5 border-l-2 border-warn pl-3 text-[12px] text-warn">
                {surpriseEvent.dossier.contradictions.map((c, idx) => (
                  <li key={idx} className="leading-snug">
                    {c}
                  </li>
                ))}
              </ul>
            )}

            <button
              type="button"
              onClick={() => setShowFullDossierSha((v) => !v)}
              className="mt-4 flex w-full items-center justify-between border-t border-ruleSubtle pt-2.5 text-left font-mono text-[10px] tabular-nums text-inkDim hover:text-inkMuted"
            >
              <span>
                {surpriseEvent.dossier.model_name || "template"} · rej{" "}
                {(surpriseEvent.dossier.grounding_rejection_rate * 100).toFixed(1)}%
              </span>
              <span className={showFullDossierSha ? "break-all pl-2" : ""}>
                {showFullDossierSha
                  ? surpriseEvent.dossier.sha256
                  : `${surpriseEvent.dossier.sha256.slice(0, 12)}…`}
              </span>
            </button>
          </section>
        )}

        {/* Provenance footer (H3 + IDs) */}
        <div className="border-t border-rule px-5 py-3 font-mono text-[10px] tabular-nums text-inkDim">
          {roi.roi_id} · H3 r5 {roi.h3_r5} · r7 {roi.h3_r7}
        </div>
      </div>
    </aside>
  );
}
