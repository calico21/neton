"use client";

/* eslint-disable @next/next/no-img-element */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
type CoverageLevel = "full" | "partial" | "empty";

const COMP_TABS: Array<{ id: ComparatorTab; label: string }> = [
  { id: "auto", label: "Best" },
  { id: "rgb", label: "RGB" },
  { id: "swir", label: "SWIR" },
  { id: "diff", label: "DIFF" },
  { id: "sar_vv", label: "SAR" },
];

const RELATION_TEXT: Record<AssertionRelation, { label: string; cls: string }> = {
  CORROBORATES: { label: "Corroborates", cls: "text-[#4CC38A]" },
  CONTRADICTS: { label: "Contradicts", cls: "text-[#D66862]" },
  NEUTRAL: { label: "Neutral", cls: "text-[#8E949E]" },
};

const CONFIDENCE_TEXT: Record<PhysicalFeatureRecord["confidence"], string> = {
  HIGH: "text-[#4CC38A]",
  MEDIUM: "text-[#F2F4F7]",
  LOW: "text-[#D9A85B]",
  OCCLUDED: "text-[#D66862]",
};

function classifySampledImage(img: HTMLImageElement): CoverageLevel | null {
  try {
    const size = 16;
    const canvas = document.createElement("canvas");
    canvas.width = size;
    canvas.height = size;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;
    ctx.drawImage(img, 0, 0, size, size);
    const { data } = ctx.getImageData(0, 0, size, size);
    const total = size * size;
    let emptyPixels = 0;
    for (let i = 0; i < data.length; i += 4) {
      const r = data[i];
      const g = data[i + 1];
      const b = data[i + 2];
      const a = data[i + 3];
      if (a < 16 || r + g + b < 18) {
        emptyPixels += 1;
      }
    }
    const ratio = emptyPixels / total;
    if (ratio > 0.92) return "empty";
    if (ratio >= 0.35) return "partial";
    return "full";
  } catch {
    return null;
  }
}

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
        <span className="text-[12px] font-medium text-[#F2F4F7]">{ch.channel}</span>
        {ch.surprise_score !== null ? (
          <span
            className={`text-[11px] font-medium tabular-nums ${
              Math.abs(ch.surprise_score) >= 2.0
                ? "text-[#D66862]"
                : Math.abs(ch.surprise_score) >= 1.0
                  ? "text-[#D9A85B]"
                  : "text-[#4CC38A]"
            }`}
          >
            S {ch.surprise_score >= 0 ? "+" : ""}
            {ch.surprise_score.toFixed(2)}
          </span>
        ) : (
          <span className="text-[11px] text-[#5F6670]">Pre-pass</span>
        )}
      </div>

      {/* Flat horizontal ACI range track */}
      <div className="relative mt-2 h-3 w-full rounded-[3px] bg-[rgba(255,255,255,0.05)]">
        <div
          className="absolute inset-y-0.5 rounded-[2px] bg-[rgba(255,255,255,0.20)]"
          style={{ left: `${bandLeft}%`, width: `${Math.max(1.5, bandRight - bandLeft)}%` }}
          title={`ACI [${ch.aci_low.toFixed(3)}, ${ch.aci_high.toFixed(3)}]`}
        />
        <div
          className="absolute inset-y-0 w-px bg-[#8E949E]"
          style={{ left: `${persistPct}%` }}
          title={`Persistence: ${ch.persistence_y_hat.toFixed(3)}`}
        />
        <div
          className="absolute inset-y-0 w-[2px] bg-[#F2F4F7]"
          style={{ left: `${yHatPct}%` }}
          title={`Model forecast: ${ch.y_hat.toFixed(3)}`}
        />
        {obsPct !== null && (
          <div
            className={`absolute top-1/2 h-2 w-2 -translate-x-1/2 -translate-y-1/2 rounded-full ${
              obsInside ? "bg-[#4CC38A]" : "bg-[#D66862]"
            }`}
            style={{ left: `${obsPct}%` }}
            title={`Observed: ${ch.y_obs?.toFixed(3)}`}
          />
        )}
      </div>

      <div className="mt-1.5 flex flex-wrap items-center justify-between gap-x-3 gap-y-0.5 text-[11px] tabular-nums text-[#8E949E]">
        <span>
          <span className="text-[#5F6670]">ŷ </span>
          <span className="text-[#F2F4F7]">{ch.y_hat.toFixed(3)}</span>
          <span className="mx-1.5 text-[#5F6670]">•</span>
          <span className="text-[#5F6670]">obs </span>
          <span className={ch.y_obs === null ? "text-[#5F6670]" : obsInside ? "text-[#4CC38A]" : "text-[#D66862]"}>
            {ch.y_obs !== null ? ch.y_obs.toFixed(3) : "—"}
          </span>
          <span className="mx-1.5 text-[#5F6670]">•</span>
          <span className="text-[#5F6670]">ν </span>
          <span className="text-[#F2F4F7]">
            {ch.nu_residual !== null
              ? `${ch.nu_residual >= 0 ? "+" : ""}${ch.nu_residual.toFixed(3)}`
              : "—"}
          </span>
        </span>
        <span className="text-[#5F6670]">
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
  prevDate: string;
  latestDate: string;
  isSar: boolean;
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
  const [coverageByUrl, setCoverageByUrl] = useState<Record<string, CoverageLevel>>({});
  const probedUrlsRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    setTab("auto");
    setSplitPct(50);
    setExpandedProv(null);
    setShowFullDossierSha(false);
  }, [roi.roi_id]);

  const probeUrl = useCallback((imgEl: HTMLImageElement, url: string) => {
    if (!url || probedUrlsRef.current.has(url)) return;
    probedUrlsRef.current.add(url);

    // Try reading directly if same-origin / CORS-clean
    const direct = classifySampledImage(imgEl);
    if (direct !== null) {
      setCoverageByUrl((prev) => (prev[url] === direct ? prev : { ...prev, [url]: direct }));
      return;
    }

    // Retry on a detached CORS-enabled Image so the visible <img> is never broken
    const detached = new Image();
    detached.crossOrigin = "anonymous";
    detached.onload = () => {
      const res = classifySampledImage(detached);
      if (res !== null) {
        setCoverageByUrl((prev) => (prev[url] === res ? prev : { ...prev, [url]: res }));
      }
    };
    detached.onerror = () => {
      // Host does not expose CORS headers; leave coverage unset silently
    };
    detached.src = url;
  }, []);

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
      if (opticalPair && !opticalPair.optical_occluded && opticalPair.latest_chip.overlay_paths.rgb) {
        const prevDate = formatUtcShort(opticalPair.previous_chip.acquired_at_utc).slice(0, 10);
        const latestDate = formatUtcShort(opticalPair.latest_chip.acquired_at_utc).slice(0, 10);
        return {
          pair: opticalPair,
          bandLabel: "Best · RGB",
          prevRel: opticalPair.previous_chip.overlay_paths.rgb ?? null,
          latestRel: opticalPair.latest_chip.overlay_paths.rgb,
          canSwipe: Boolean(opticalPair.previous_chip.overlay_paths.rgb),
          prevLabel: `T_t−1  ${prevDate}`,
          latestLabel: `T_t  ${latestDate}`,
          prevDate,
          latestDate,
          isSar: false,
          note: "Clear optical capture prioritized",
        };
      }
      if (sarPair && sarPair.latest_chip.overlay_paths.sar_vv) {
        const prevDate = formatUtcShort(sarPair.previous_chip.acquired_at_utc).slice(0, 10);
        const latestDate = formatUtcShort(sarPair.latest_chip.acquired_at_utc).slice(0, 10);
        return {
          pair: sarPair,
          bandLabel: "Best · SAR VV",
          prevRel: sarPair.previous_chip.overlay_paths.sar_vv ?? null,
          latestRel: sarPair.latest_chip.overlay_paths.sar_vv,
          canSwipe: Boolean(sarPair.previous_chip.overlay_paths.sar_vv),
          prevLabel: `T_t−1  ${prevDate}`,
          latestLabel: `T_t  ${latestDate}`,
          prevDate,
          latestDate,
          isSar: true,
          note: opticalPair?.optical_occluded
            ? "Optical occluded — showing cloud-piercing SAR"
            : "SAR capture active",
        };
      }
      if (opticalPair) {
        const latestCloudy = opticalPair.optical_occluded;
        const prevClear =
          !opticalPair.previous_chip.optical_occluded &&
          Boolean(opticalPair.previous_chip.overlay_paths.rgb);
        if (latestCloudy && prevClear) {
          const band = opticalPair.latest_chip.overlay_paths.swir ? "swir" : "rgb";
          const prevDate = formatUtcShort(opticalPair.previous_chip.acquired_at_utc).slice(0, 10);
          const latestDate = formatUtcShort(opticalPair.latest_chip.acquired_at_utc).slice(0, 10);
          return {
            pair: opticalPair,
            bandLabel: `Best · Clear vs ${band.toUpperCase()}`,
            prevRel: opticalPair.previous_chip.overlay_paths.rgb ?? null,
            latestRel: opticalPair.latest_chip.overlay_paths[band] ?? null,
            canSwipe: Boolean(
              opticalPair.previous_chip.overlay_paths.rgb &&
                opticalPair.latest_chip.overlay_paths[band],
            ),
            prevLabel: `Clear  ${prevDate}`,
            latestLabel: `${band.toUpperCase()}  ${latestDate}`,
            prevDate,
            latestDate,
            isSar: false,
            note: "Latest optical cloudy — paired with prior clear RGB",
          };
        }
        const fallbackBand = opticalPair.latest_chip.overlay_paths.swir
          ? "swir"
          : opticalPair.latest_chip.overlay_paths.rgb
            ? "rgb"
            : null;
        if (fallbackBand) {
          const prevDate = formatUtcShort(opticalPair.previous_chip.acquired_at_utc).slice(0, 10);
          const latestDate = formatUtcShort(opticalPair.latest_chip.acquired_at_utc).slice(0, 10);
          return {
            pair: opticalPair,
            bandLabel: `Best · ${fallbackBand.toUpperCase()}`,
            prevRel: opticalPair.previous_chip.overlay_paths[fallbackBand] ?? null,
            latestRel: opticalPair.latest_chip.overlay_paths[fallbackBand] ?? null,
            canSwipe: Boolean(opticalPair.previous_chip.overlay_paths[fallbackBand]),
            prevLabel: `T_t−1  ${prevDate}`,
            latestLabel: `T_t  ${latestDate}`,
            prevDate,
            latestDate,
            isSar: false,
            note: opticalPair.latest_chip.fallback_reason || "Fallback channel selected",
          };
        }
      }
      return null;
    }

    if (tab === "diff") {
      const pair =
        chipPairs.find(
          (p) => p.sensor === "SAR_C" && p.diff_overlay_path && opticalPair?.optical_occluded,
        ) ??
        chipPairs.find((p) => p.diff_overlay_path || p.latest_chip.overlay_paths.diff) ??
        chipPairs[0];
      const diffRel =
        pair.diff_overlay_path ??
        pair.latest_chip.overlay_paths.diff ??
        pair.previous_chip.overlay_paths.diff ??
        null;
      const latestDate = formatUtcShort(pair.latest_chip.acquired_at_utc).slice(0, 10);
      return {
        pair,
        bandLabel: `DIFF · ${pair.sensor}`,
        prevRel: null,
        latestRel: diffRel,
        canSwipe: false,
        prevLabel: "",
        latestLabel: `Delta  ${latestDate}`,
        prevDate: "",
        latestDate,
        isSar: pair.sensor === "SAR_C",
        note: pair.geometry_match_note,
      };
    }

    const pair =
      chipPairs.find((p) => p.latest_chip.overlay_paths[tab] || p.previous_chip.overlay_paths[tab]) ??
      null;
    if (!pair) return null;
    const prevRel = pair.previous_chip.overlay_paths[tab] ?? null;
    const latestRel = pair.latest_chip.overlay_paths[tab] ?? null;
    const prevDate = formatUtcShort(pair.previous_chip.acquired_at_utc).slice(0, 10);
    const latestDate = formatUtcShort(pair.latest_chip.acquired_at_utc).slice(0, 10);
    return {
      pair,
      bandLabel: tab.toUpperCase(),
      prevRel,
      latestRel,
      canSwipe: Boolean(prevRel && latestRel),
      prevLabel: `T_t−1  ${prevDate}`,
      latestLabel: `T_t  ${latestDate}`,
      prevDate,
      latestDate,
      isSar: tab === "sar_vv" || pair.sensor === "SAR_C",
      note: pair.geometry_match_note,
    };
  }, [chipPairs, tab]);

  const opticalOccluded =
    Boolean(detections?.optical_occluded) ||
    chipPairs.some(
      (p) => p.sensor !== "SAR_C" && (p.optical_occluded || p.latest_chip.optical_occluded),
    );

  const latestOpticalCloudPct = useMemo(() => {
    const opt = chipPairs.find((p) => p.sensor !== "SAR_C");
    if (!opt || opt.latest_chip.cloud_fraction === null) return null;
    return Math.round(opt.latest_chip.cloud_fraction * 100);
  }, [chipPairs]);

  const shockTargetNode = roi.linked_node_ids[0] || roi.roi_id;
  const latestUrl = resolved?.latestRel ? resolveArtifactUrl(resolved.latestRel) : null;
  const prevUrl =
    resolved?.canSwipe && resolved.prevRel ? resolveArtifactUrl(resolved.prevRel) : null;
  const latestCoverage = latestUrl ? coverageByUrl[latestUrl] : undefined;
  const prevCoverage = prevUrl ? coverageByUrl[prevUrl] : undefined;

  const emptyCoverageText = (dateStr: string) =>
    resolved?.isSar
      ? `No radar swath coverage (${dateStr})`
      : `No swath coverage (${dateStr})`;

  return (
    <div className="neton-matte-panel flex h-full w-full flex-col overflow-hidden rounded-[16px] text-[#F2F4F7]">
      {/* Dossier Header */}
      <header className="border-b border-[rgba(255,255,255,0.08)] px-5 py-4">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <h2 className="text-[16px] font-semibold leading-tight tracking-[-0.015em] text-[#F2F4F7]">
              {roi.name}
            </h2>
            <p className="mt-1 text-[11px] tabular-nums text-[#8E949E]">
              {roi.category.replace("_", " ")} • {roi.country} •{" "}
              {roi.lat.toFixed(4)}°, {roi.lon.toFixed(4)}°
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close inspector"
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-[rgba(255,255,255,0.10)] bg-[rgba(255,255,255,0.03)] text-[#8E949E] transition-colors hover:border-[rgba(255,255,255,0.22)] hover:text-[#F2F4F7]"
          >
            <X className="h-3.5 w-3.5" strokeWidth={1.6} />
          </button>
        </div>

        <div className="mt-3 flex flex-wrap items-center gap-3">
          <button
            type="button"
            onClick={() => onInjectShock(shockTargetNode)}
            className="inline-flex h-[30px] items-center gap-1.5 rounded-[7px] bg-[#FFFFFF] px-3 text-[11px] font-semibold text-[#0B0D0F] transition-colors hover:bg-[#E8EAED]"
          >
            <Zap className="h-3 w-3 text-[#D66862]" strokeWidth={1.8} />
            <span>Simulate −50% shock</span>
          </button>

          {nextPass && (
            <button
              type="button"
              onClick={() => onSelectSatellite(nextPass.norad_id)}
              className="text-[11px] text-[#8E949E] transition-colors hover:text-[#F2F4F7]"
            >
              Next pass: <span className="font-medium text-[#F2F4F7]">{nextPass.satellite_name}</span>
              <span
                className={`ml-1.5 text-[11px] ${
                  nextPass.recommended_modality === "FORCE_SAR_S5P" ? "text-[#D9A85B]" : "text-[#4CC38A]"
                }`}
              >
                {nextPass.recommended_modality === "FORCE_SAR_S5P" ? "SAR" : "Optical"}
              </span>
            </button>
          )}
        </div>
      </header>

      <div className="neton-scroller flex-1 overflow-y-auto">
        {/* Discreet Cloud Notice (2px left rule) */}
        {opticalOccluded && (
          <div className="border-b border-[rgba(255,255,255,0.08)] px-5 py-3">
            <div className="border-l-2 border-[#D9A85B] pl-3 text-[11.5px] leading-snug text-[#8E949E]">
              <span className="font-medium text-[#D9A85B]">
                Cloud cover{latestOpticalCloudPct !== null ? ` (${latestOpticalCloudPct}%)` : ""}
              </span>
              {" — "}
              latest optical scene is obscured. Best mode prioritizes prior clear imagery or cloud-piercing SAR.
            </div>
          </div>
        )}

        {/* Full-Width Swipe Comparator */}
        <section className="border-b border-[rgba(255,255,255,0.08)]">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[rgba(255,255,255,0.06)] px-5">
            <div role="tablist" aria-label="Imagery band comparator" className="flex items-center gap-4">
              {COMP_TABS.map((t) => {
                const enabled = tabAvailability.has(t.id);
                const active = tab === t.id;
                return (
                  <button
                    key={t.id}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    disabled={!enabled}
                    onClick={() => {
                      setTab(t.id);
                      setSplitPct(50);
                    }}
                    className={`relative py-2.5 text-[11px] font-medium transition-colors ${
                      !enabled
                        ? "cursor-not-allowed text-[#5F6670]/50"
                        : active
                          ? "text-[#F2F4F7]"
                          : "text-[#8E949E] hover:text-[#F2F4F7]"
                    }`}
                  >
                    {t.label}
                    {active && enabled && (
                      <span className="absolute inset-x-0 bottom-[-1px] h-[2px] bg-[#FFFFFF]" />
                    )}
                  </button>
                );
              })}
            </div>
            {resolved && (
              <span className="text-[11px] tabular-nums text-[#8E949E]">
                {resolved.pair.sensor} • {resolved.pair.latest_chip.gsd_m} m GSD
              </span>
            )}
          </div>

          {!resolved || !latestUrl ? (
            <div className="px-5 py-10 text-center text-[12px] text-[#5F6670]">
              No co-registered satellite chip pair available for {roi.roi_id} in the current bundle.
            </div>
          ) : (
            <div>
              <div className="relative aspect-[16/10] w-full select-none overflow-hidden bg-[#06080A]">
                {/* Base image (previous T_t-1 when swiping, otherwise latest) */}
                <img
                  src={prevUrl ?? latestUrl}
                  alt={`${roi.name} ${prevUrl ? "previous" : "latest"}`}
                  onLoad={(e) => probeUrl(e.currentTarget, prevUrl ?? latestUrl)}
                  className="absolute inset-0 h-full w-full object-cover"
                />

                {/* Real pixel coverage notice for previous (right half) */}
                {resolved.canSwipe && prevUrl && prevCoverage === "empty" && (
                  <div
                    className="pointer-events-none absolute inset-0 flex items-center justify-end bg-[#06080A]/80 pr-4"
                    style={{ clipPath: `inset(0 0 0 ${splitPct}%)` }}
                  >
                    <div className="max-w-[46%] rounded-[6px] border border-[rgba(255,255,255,0.14)] bg-[rgba(6,8,10,0.88)] px-2.5 py-1.5 text-center text-[11px] text-[#8E949E]">
                      {emptyCoverageText(resolved.prevDate)}
                    </div>
                  </div>
                )}
                {resolved.canSwipe && prevUrl && prevCoverage === "partial" && (
                  <div
                    className="pointer-events-none absolute inset-0"
                    style={{ clipPath: `inset(0 0 0 ${splitPct}%)` }}
                  >
                    <span className="absolute right-2 top-2 rounded-full border border-[rgba(217,168,91,0.5)] bg-[rgba(6,8,10,0.82)] px-2 py-0.5 text-[10.5px] text-[#D9A85B]">
                      Partial swath coverage
                    </span>
                  </div>
                )}

                {resolved.canSwipe && (
                  <>
                    <img
                      src={latestUrl}
                      alt={`${roi.name} latest`}
                      onLoad={(e) => probeUrl(e.currentTarget, latestUrl)}
                      className="absolute inset-0 h-full w-full object-cover"
                      style={{ clipPath: `inset(0 ${100 - splitPct}% 0 0)` }}
                    />

                    {/* Real pixel coverage notice for latest (left half) */}
                    {latestCoverage === "empty" && (
                      <div
                        className="pointer-events-none absolute inset-0 flex items-center justify-start bg-[#06080A]/80 pl-4"
                        style={{ clipPath: `inset(0 ${100 - splitPct}% 0 0)` }}
                      >
                        <div className="max-w-[46%] rounded-[6px] border border-[rgba(255,255,255,0.14)] bg-[rgba(6,8,10,0.88)] px-2.5 py-1.5 text-center text-[11px] text-[#8E949E]">
                          {emptyCoverageText(resolved.latestDate)}
                        </div>
                      </div>
                    )}
                    {latestCoverage === "partial" && (
                      <div
                        className="pointer-events-none absolute inset-0"
                        style={{ clipPath: `inset(0 ${100 - splitPct}% 0 0)` }}
                      >
                        <span className="absolute left-2 top-2 rounded-full border border-[rgba(217,168,91,0.5)] bg-[rgba(6,8,10,0.82)] px-2 py-0.5 text-[10.5px] text-[#D9A85B]">
                          Partial swath coverage
                        </span>
                      </div>
                    )}

                    <div
                      aria-hidden="true"
                      className="pointer-events-none absolute inset-y-0 w-px bg-[#FFFFFF]"
                      style={{ left: `${splitPct}%` }}
                    >
                      <div className="absolute left-1/2 top-1/2 h-6 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full border border-[#FFFFFF] bg-[#06080A]" />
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
                    <span className="pointer-events-none absolute bottom-2 left-2 rounded-full border border-[rgba(255,255,255,0.14)] bg-[rgba(6,8,10,0.82)] px-2 py-0.5 text-[10.5px] tabular-nums text-[#F2F4F7]">
                      {resolved.latestLabel}
                    </span>
                    <span className="pointer-events-none absolute bottom-2 right-2 rounded-full border border-[rgba(255,255,255,0.14)] bg-[rgba(6,8,10,0.82)] px-2 py-0.5 text-[10.5px] tabular-nums text-[#8E949E]">
                      {resolved.prevLabel}
                    </span>
                  </>
                )}

                {!resolved.canSwipe && (
                  <>
                    {latestCoverage === "empty" && (
                      <div className="pointer-events-none absolute inset-0 flex items-center justify-center bg-[#06080A]/80 p-4">
                        <div className="rounded-[6px] border border-[rgba(255,255,255,0.14)] bg-[rgba(6,8,10,0.88)] px-3 py-2 text-center text-[11px] text-[#8E949E]">
                          {emptyCoverageText(resolved.latestDate)}
                        </div>
                      </div>
                    )}
                    {latestCoverage === "partial" && (
                      <span className="pointer-events-none absolute left-2 top-2 rounded-full border border-[rgba(217,168,91,0.5)] bg-[rgba(6,8,10,0.82)] px-2 py-0.5 text-[10.5px] text-[#D9A85B]">
                        Partial swath coverage
                      </span>
                    )}
                    <span className="pointer-events-none absolute bottom-2 left-2 rounded-full border border-[rgba(255,255,255,0.14)] bg-[rgba(6,8,10,0.82)] px-2 py-0.5 text-[10.5px] tabular-nums text-[#F2F4F7]">
                      {resolved.latestLabel}
                    </span>
                  </>
                )}
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 px-5 py-2 text-[11px] text-[#8E949E]">
                <span>
                  {resolved.bandLabel} • {resolved.note}
                </span>
                <span className="tabular-nums text-[#5F6670]">
                  {resolved.pair.latest_chip.cloud_fraction !== null
                    ? `Cloud ${Math.round(resolved.pair.latest_chip.cloud_fraction * 100)}%`
                    : "All-weather"}
                </span>
              </div>
            </div>
          )}
        </section>

        {/* Physical Detections & Metrics Table */}
        <section className="border-b border-[rgba(255,255,255,0.08)] px-5 py-4">
          <div className="mb-2 flex items-baseline justify-between">
            <h3 className="text-[12px] font-medium text-[#F2F4F7]">Detections &amp; metrics</h3>
            {detections && (
              <span className="text-[11px] tabular-nums text-[#8E949E]">
                {detections.physical_features.length} features
              </span>
            )}
          </div>

          {!detections || detections.physical_features.length === 0 ? (
            <p className="py-3 text-[11.5px] text-[#5F6670]">
              No verified detection features attached for this ROI yet.
            </p>
          ) : (
            <table className="w-full border-collapse text-left">
              <thead>
                <tr className="border-b border-[rgba(255,255,255,0.08)] text-[10.5px] font-normal text-[#5F6670]">
                  <th className="py-1.5 pr-2 font-normal">Observable</th>
                  <th className="px-2 py-1.5 text-right font-normal">Value</th>
                  <th className="px-2 py-1.5 text-right font-normal">z</th>
                  <th className="py-1.5 pl-2 text-right font-normal">Conf</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[rgba(255,255,255,0.06)]">
                {detections.physical_features.map((feat) => {
                  const isOpen = expandedProv === feat.feature_id;
                  return (
                    <tr
                      key={feat.feature_id}
                      onClick={() => setExpandedProv(isOpen ? null : feat.feature_id)}
                      className="cursor-pointer align-top transition-colors hover:bg-[rgba(255,255,255,0.04)]"
                    >
                      <td className="py-2 pr-2">
                        <div className="text-[12px] text-[#F2F4F7]">{feat.observable_channel}</div>
                        <div className="text-[10.5px] text-[#8E949E]">{feat.detector_name}</div>
                        {isOpen && (
                          <div className="mt-1.5 space-y-0.5 font-mono text-[10.5px] tabular-nums text-[#8E949E]">
                            <div className="text-[#8E949E]">{feat.physical_scale_note}</div>
                            <div>T_v {formatUtcShort(feat.acquired_at_utc)}</div>
                            <div>T_k {formatUtcShort(feat.published_at_utc)}</div>
                            <div className="break-all text-[#5F6670]">
                              {feat.source_sha256}
                            </div>
                            <div className="text-[#5F6670]">{feat.locator}</div>
                          </div>
                        )}
                      </td>
                      <td className="whitespace-nowrap px-2 py-2 text-right text-[11px] tabular-nums text-[#F2F4F7]">
                        {feat.value.toLocaleString("en-US", { maximumFractionDigits: 3 })}
                        <span className="ml-1 text-[10.5px] text-[#5F6670]">{feat.unit}</span>
                      </td>
                      <td
                        className={`whitespace-nowrap px-2 py-2 text-right text-[11px] tabular-nums ${
                          feat.z_score !== null && Math.abs(feat.z_score) >= 2
                            ? "text-[#D9A85B]"
                            : "text-[#8E949E]"
                        }`}
                      >
                        {feat.z_score !== null
                          ? `${feat.z_score >= 0 ? "+" : ""}${feat.z_score.toFixed(2)}`
                          : "—"}
                      </td>
                      <td
                        className={`whitespace-nowrap py-2 pl-2 text-right text-[11px] ${CONFIDENCE_TEXT[feat.confidence]}`}
                      >
                        {feat.confidence.toLowerCase()}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
          <div className="mt-2 text-[10.5px] text-[#5F6670]">
            Click any row to inspect full SHA-256 provenance and bitemporal stamps.
          </div>
        </section>

        {/* Prediction vs Reality (ACI) */}
        <section className="border-b border-[rgba(255,255,255,0.08)] px-5 py-4">
          <div className="mb-1 flex items-baseline justify-between">
            <h3 className="text-[12px] font-medium text-[#F2F4F7]">Forecast vs observed (ACI)</h3>
            {surpriseEvent && (
              <span className="text-[11px] tabular-nums text-[#8E949E]">
                max |S| {surpriseEvent.max_abs_surprise.toFixed(2)}
              </span>
            )}
          </div>

          {!surpriseEvent || surpriseEvent.channels.length === 0 ? (
            <p className="py-3 text-[11.5px] text-[#5F6670]">
              Awaiting pre-overpass forecast pairing for this ROI.
            </p>
          ) : (
            <div className="divide-y divide-[rgba(255,255,255,0.06)]">
              {surpriseEvent.channels.map((ch) => (
                <AcGaugeRow key={ch.channel} ch={ch} />
              ))}
            </div>
          )}
        </section>

        {/* Evidence & Contradictions */}
        {surpriseEvent && (
          <section className="border-b border-[rgba(255,255,255,0.08)] px-5 py-4">
            <div className="mb-3 flex items-baseline justify-between">
              <h3 className="text-[12px] font-medium text-[#F2F4F7]">Evidence &amp; contradictions</h3>
              <span className={`text-[11px] font-medium ${RELATION_TEXT[surpriseEvent.relation].cls}`}>
                {RELATION_TEXT[surpriseEvent.relation].label}
              </span>
            </div>

            <div className="mb-3 flex flex-wrap items-center gap-6 text-[11px] tabular-nums text-[#8E949E]">
              <span>
                <span className="text-[#5F6670]">Clusters </span>
                <span className="text-[#F2F4F7]">{surpriseEvent.anti_echo_cluster_count}</span>
              </span>
              <span>
                <span className="text-[#5F6670]">Entropy H </span>
                <span className={surpriseEvent.contradiction_entropy_h >= 0.6 ? "text-[#D9A85B]" : "text-[#F2F4F7]"}>
                  {surpriseEvent.contradiction_entropy_h.toFixed(3)} bits
                </span>
              </span>
            </div>

            {surpriseEvent.evidence.length === 0 ? (
              <p className="text-[11.5px] text-[#5F6670]">No quote citations attached.</p>
            ) : (
              <div className="divide-y divide-[rgba(255,255,255,0.06)]">
                {surpriseEvent.evidence.map((ev) => (
                  <article key={ev.evidence_id} className="py-3 first:pt-0 last:pb-0">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 text-[11px]">
                          <span className="text-[#8E949E]">{ev.source}</span>
                          <span className={RELATION_TEXT[ev.direction].cls}>
                            {RELATION_TEXT[ev.direction].label}
                          </span>
                        </div>
                        <div className="mt-0.5 text-[12px] font-medium leading-snug text-[#F2F4F7]">
                          {ev.title}
                        </div>
                      </div>
                      {ev.url && (
                        <a
                          href={ev.url}
                          target="_blank"
                          rel="noreferrer"
                          className="shrink-0 p-1 text-[#8E949E] transition-colors hover:text-[#F2F4F7]"
                          title="Open source"
                        >
                          <ExternalLink className="h-3.5 w-3.5" strokeWidth={1.5} />
                        </a>
                      )}
                    </div>
                    <blockquote className="mt-1.5 border-l-2 border-[rgba(255,255,255,0.16)] pl-2.5 text-[12px] leading-relaxed text-[#8E949E]">
                      “{ev.verbatim_quote}”
                    </blockquote>
                    <div className="mt-1.5 font-mono text-[10.5px] tabular-nums text-[#5F6670]">
                      T_v {formatUtcShort(ev.valid_at_utc).slice(0, 16)} • T_k{" "}
                      {formatUtcShort(ev.published_at_utc).slice(0, 16)} •{" "}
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
              <h3 className="text-[12px] font-medium text-[#F2F4F7]">Hypothesis dossier</h3>
              <span
                className={`text-[11px] ${
                  surpriseEvent.dossier.badge === "LLM_VERIFIED" ? "text-[#4CC38A]" : "text-[#8E949E]"
                }`}
              >
                {surpriseEvent.dossier.badge === "LLM_VERIFIED"
                  ? "LLM verified"
                  : "Deterministic template"}
              </span>
            </div>

            <p className="text-[12px] leading-relaxed text-[#8E949E]">
              {surpriseEvent.dossier.summary}
            </p>

            {surpriseEvent.dossier.key_findings.length > 0 && (
              <ul className="mt-3 space-y-1.5 text-[12px] text-[#F2F4F7]">
                {surpriseEvent.dossier.key_findings.map((finding, idx) => (
                  <li key={idx} className="flex gap-2">
                    <span className="text-[#5F6670]">—</span>
                    <span className="leading-snug text-[#8E949E]">{finding}</span>
                  </li>
                ))}
              </ul>
            )}

            {surpriseEvent.dossier.contradictions.length > 0 && (
              <ul className="mt-3 space-y-1.5 border-l-2 border-[#D9A85B] pl-3 text-[12px] text-[#D9A85B]">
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
              className="mt-4 flex w-full items-center justify-between border-t border-[rgba(255,255,255,0.06)] pt-2.5 text-left font-mono text-[10.5px] tabular-nums text-[#5F6670] hover:text-[#8E949E]"
            >
              <span>
                {surpriseEvent.dossier.model_name || "template"} • rej{" "}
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
        <div className="border-t border-[rgba(255,255,255,0.08)] px-5 py-3 font-mono text-[10.5px] tabular-nums text-[#5F6670]">
          {roi.roi_id} • H3 r5 {roi.h3_r5} • r7 {roi.h3_r7}
        </div>
      </div>
    </div>
  );
}
