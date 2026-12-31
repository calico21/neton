"use client";

/* eslint-disable @next/next/no-img-element */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { X } from "lucide-react";
import { resolveArtifactUrl } from "@/lib/data_client";
import type { ChipPair, RoiDetectionsPayload, SurpriseEvent } from "@/lib/types";

export type HeroSensorMode = "s1" | "s2" | "ir";

export interface HeroRoiLike {
  roi_id: string;
  name: string;
  country?: string;
  region?: string;
  category: string;
  lat: number;
  lon: number;
}

export interface RoiHeroCardProps {
  roi: HeroRoiLike;
  chipPairs: ChipPair[];
  detections: RoiDetectionsPayload | null;
  surpriseEvents: SurpriseEvent[];
  nextPassText: string | null;
  nextPassLabel: string;
  sensorMode: HeroSensorMode;
  onSensorModeChange: (mode: HeroSensorMode) => void;
  portWatchTotal?: number | null;
  onInspect: () => void;
  onClose: () => void;
  className?: string;
}

type CoverageLevel = "full" | "partial" | "empty";

const SECTOR_LABEL: Record<string, string> = {
  chokepoint: "Maritime",
  port: "Port",
  semiconductor: "Semis",
  energy: "Energy",
  energy_materials: "Energy",
  minerals: "Minerals",
  ai_power_space: "AI / Space",
};

function shortRoiName(raw: string): string {
  const cleaned = raw.replace(/\s*\([^)]*\)\s*/g, " ").replace(/\s+/g, " ").trim();
  return cleaned || raw;
}

function formatCoordShort(lat: number, lon: number): string {
  const latStr = `${Math.abs(lat).toFixed(2)}° ${lat >= 0 ? "N" : "S"}`;
  const lonStr = `${Math.abs(lon).toFixed(2)}° ${lon >= 0 ? "E" : "W"}`;
  return `${latStr}, ${lonStr}`;
}

function esriStaticTileUrl(lat: number, lon: number, zoom = 11): string {
  const clampedLat = Math.max(-85.0511, Math.min(85.0511, lat));
  const n = 2 ** zoom;
  const x = Math.max(0, Math.min(n - 1, Math.floor(((lon + 180) / 360) * n)));
  const rad = (clampedLat * Math.PI) / 180;
  const y = Math.max(
    0,
    Math.min(
      n - 1,
      Math.floor(((1 - Math.log(Math.tan(rad) + 1 / Math.cos(rad)) / Math.PI) / 2) * n),
    ),
  );
  return `https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/${zoom}/${y}/${x}`;
}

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
    let emptyPixels = 0;
    for (let i = 0; i < data.length; i += 4) {
      const r = data[i];
      const g = data[i + 1];
      const b = data[i + 2];
      const a = data[i + 3];
      if (a < 16 || r + g + b < 18) emptyPixels += 1;
    }
    const ratio = emptyPixels / (size * size);
    if (ratio > 0.92) return "empty";
    if (ratio >= 0.35) return "partial";
    return "full";
  } catch {
    return null;
  }
}

function buildSmoothBezierPath(values: number[], width: number, height: number, padY = 6): string {
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = Math.max(max - min, 1e-6);
  const pts = values.map((v, i) => ({
    x: values.length === 1 ? width / 2 : (i / (values.length - 1)) * width,
    y: height - padY - ((v - min) / span) * (height - padY * 2),
  }));
  if (pts.length === 1) return `M 0 ${pts[0].y.toFixed(2)} L ${width} ${pts[0].y.toFixed(2)}`;
  let d = `M ${pts[0].x.toFixed(2)} ${pts[0].y.toFixed(2)}`;
  for (let i = 0; i < pts.length - 1; i += 1) {
    const p0 = pts[i];
    const p1 = pts[i + 1];
    const cx = ((p0.x + p1.x) / 2).toFixed(2);
    d += ` C ${cx} ${p0.y.toFixed(2)}, ${cx} ${p1.y.toFixed(2)}, ${p1.x.toFixed(2)} ${p1.y.toFixed(2)}`;
  }
  return d;
}

export function RoiHeroCard({
  roi,
  chipPairs,
  detections,
  surpriseEvents,
  nextPassText,
  nextPassLabel,
  sensorMode,
  onSensorModeChange,
  portWatchTotal = null,
  onInspect,
  onClose,
  className = "",
}: RoiHeroCardProps) {
  const [coverageByUrl, setCoverageByUrl] = useState<Record<string, CoverageLevel>>({});
  const probedUrlsRef = useRef<Set<string>>(new Set());
  const [imgFailedUrl, setImgFailedUrl] = useState<string | null>(null);

  const probeUrl = useCallback((imgEl: HTMLImageElement, url: string) => {
    if (!url || probedUrlsRef.current.has(url)) return;
    probedUrlsRef.current.add(url);
    const direct = classifySampledImage(imgEl);
    if (direct !== null) {
      setCoverageByUrl((prev) => (prev[url] === direct ? prev : { ...prev, [url]: direct }));
      return;
    }
    const detached = new Image();
    detached.crossOrigin = "anonymous";
    detached.onload = () => {
      const res = classifySampledImage(detached);
      if (res !== null) {
        setCoverageByUrl((prev) => (prev[url] === res ? prev : { ...prev, [url]: res }));
      }
    };
    detached.onerror = () => {
      // Leave unset when remote host blocks CORS
    };
    detached.src = url;
  }, []);

  const opticalPair = useMemo(
    () => chipPairs.find((p) => p.sensor !== "SAR_C") ?? null,
    [chipPairs],
  );
  const sarPair = useMemo(
    () => chipPairs.find((p) => p.sensor === "SAR_C") ?? null,
    [chipPairs],
  );

  const esriFallbackUrl = useMemo(
    () => esriStaticTileUrl(roi.lat, roi.lon, 11),
    [roi.lat, roi.lon],
  );

  const resolvedThumb = useMemo(() => {
    const clearLatestOpticalRgb =
      opticalPair &&
      !opticalPair.optical_occluded &&
      !opticalPair.latest_chip.optical_occluded &&
      opticalPair.latest_chip.overlay_paths.rgb
        ? resolveArtifactUrl(opticalPair.latest_chip.overlay_paths.rgb)
        : null;
    const clearPrevOpticalRgb =
      opticalPair &&
      !opticalPair.previous_chip.optical_occluded &&
      opticalPair.previous_chip.overlay_paths.rgb
        ? resolveArtifactUrl(opticalPair.previous_chip.overlay_paths.rgb)
        : null;

    if (sensorMode === "s2") {
      if (clearLatestOpticalRgb) {
        return { url: clearLatestOpticalRgb, kind: "chip_s2" as const, isProbeable: false };
      }
      if (clearPrevOpticalRgb) {
        return { url: clearPrevOpticalRgb, kind: "chip_s2" as const, isProbeable: false };
      }
      return { url: esriFallbackUrl, kind: "esri" as const, isProbeable: false };
    }

    if (sensorMode === "s1") {
      const sarRel =
        sarPair?.latest_chip.overlay_paths.sar_vv ??
        sarPair?.previous_chip.overlay_paths.sar_vv ??
        null;
      if (sarRel) {
        return { url: resolveArtifactUrl(sarRel), kind: "chip_s1" as const, isProbeable: true };
      }
      if (clearLatestOpticalRgb) {
        return { url: clearLatestOpticalRgb, kind: "fallback" as const, isProbeable: false };
      }
      if (clearPrevOpticalRgb) {
        return { url: clearPrevOpticalRgb, kind: "fallback" as const, isProbeable: false };
      }
      return { url: esriFallbackUrl, kind: "esri" as const, isProbeable: false };
    }

    // "ir" -> prefer clear SWIR, else latest SWIR, else Esri fallback
    const swirClearLatest =
      opticalPair &&
      !opticalPair.optical_occluded &&
      !opticalPair.latest_chip.optical_occluded &&
      opticalPair.latest_chip.overlay_paths.swir
        ? resolveArtifactUrl(opticalPair.latest_chip.overlay_paths.swir)
        : null;
    const swirClearPrev =
      opticalPair &&
      !opticalPair.previous_chip.optical_occluded &&
      opticalPair.previous_chip.overlay_paths.swir
        ? resolveArtifactUrl(opticalPair.previous_chip.overlay_paths.swir)
        : null;
    const swirAnyLatest = opticalPair?.latest_chip.overlay_paths.swir
      ? resolveArtifactUrl(opticalPair.latest_chip.overlay_paths.swir)
      : null;

    if (swirClearLatest) return { url: swirClearLatest, kind: "chip_ir" as const, isProbeable: true };
    if (swirClearPrev) return { url: swirClearPrev, kind: "chip_ir" as const, isProbeable: true };
    if (swirAnyLatest) return { url: swirAnyLatest, kind: "chip_ir" as const, isProbeable: true };
    return { url: esriFallbackUrl, kind: "esri" as const, isProbeable: false };
  }, [sensorMode, opticalPair, sarPair, esriFallbackUrl]);

  useEffect(() => {
    setImgFailedUrl(null);
  }, [resolvedThumb.url]);

  const effectiveImgUrl =
    imgFailedUrl === resolvedThumb.url ? esriFallbackUrl : resolvedThumb.url;
  const coverage = resolvedThumb.isProbeable ? coverageByUrl[effectiveImgUrl] : undefined;
  const showPartialBadge = coverage === "partial" || coverage === "empty";

  // KPI metrics — strictly real data or honest "—"
  const vesselsValue = useMemo(() => {
    const sarCount = detections?.summary_counts?.sar_cfar_vessels;
    if (typeof sarCount === "number" && Number.isFinite(sarCount)) return sarCount;
    if (typeof portWatchTotal === "number" && Number.isFinite(portWatchTotal)) {
      return portWatchTotal;
    }
    return null;
  }, [detections, portWatchTotal]);

  const berthsPct = useMemo(() => {
    const feat = detections?.physical_features?.find(
      (f) =>
        f.confidence !== "OCCLUDED" &&
        f.observable_channel.toLowerCase().includes("berth") &&
        Number.isFinite(f.value),
    );
    if (!feat) return null;
    const pct = feat.value <= 1 && feat.unit !== "%" ? feat.value * 100 : feat.value;
    return Math.max(0, Math.min(100, Math.round(pct)));
  }, [detections]);

  const cloudPct = useMemo(() => {
    const cf = opticalPair?.latest_chip.cloud_fraction;
    if (typeof cf !== "number" || !Number.isFinite(cf)) return null;
    return Math.max(0, Math.min(100, Math.round(cf * 100)));
  }, [opticalPair]);

  const cloudColor =
    cloudPct === null
      ? "#8E949E"
      : cloudPct >= 60
        ? "#D66862"
        : cloudPct >= 30
          ? "#D9A85B"
          : "#F2F4F7";

  // Real trailing series (>= 2 points only; never invent a fake wave)
  const sparkValues = useMemo(() => {
    const vals = surpriseEvents
      .slice()
      .sort(
        (a, b) =>
          new Date(a.acquired_at_utc).getTime() - new Date(b.acquired_at_utc).getTime(),
      )
      .map((e) => e.max_abs_surprise)
      .filter((v) => typeof v === "number" && Number.isFinite(v));
    return vals;
  }, [surpriseEvents]);

  const sparkPaths = useMemo(() => {
    if (sparkValues.length < 2) return null;
    const w = 264;
    const h = 42;
    const line = buildSmoothBezierPath(sparkValues, w, h, 5);
    const area = `${line} L ${w} ${h} L 0 ${h} Z`;
    return { line, area, w, h };
  }, [sparkValues]);

  const sectorLabel =
    SECTOR_LABEL[roi.category] ??
    roi.category
      .replace(/_/g, " ")
      .replace(/\b\w/g, (ch) => ch.toUpperCase());

  const gradientId = `roi-spark-${roi.roi_id.replace(/[^a-z0-9]/gi, "")}`;
  const fillId = `${gradientId}-fill`;

  return (
    <aside
      aria-label={`ROI inspector: ${roi.name}`}
      className={`neton-glass flex w-[300px] max-h-[calc(100vh-140px)] flex-col overflow-hidden rounded-[16px] text-[#F2F4F7] ${className}`}
    >
      {/* Full-bleed satellite photo header */}
      <div className="relative h-[176px] w-full shrink-0 overflow-hidden bg-[#06080A]">
        <img
          src={effectiveImgUrl}
          alt={`${shortRoiName(roi.name)} satellite preview (${sensorMode.toUpperCase()})`}
          onLoad={(e) => {
            if (resolvedThumb.isProbeable) {
              probeUrl(e.currentTarget, effectiveImgUrl);
            }
          }}
          onError={() => {
            if (imgFailedUrl !== resolvedThumb.url && resolvedThumb.url !== esriFallbackUrl) {
              setImgFailedUrl(resolvedThumb.url);
            }
          }}
          className="h-full w-full object-cover"
        />

        {/* Seamless dark bottom fade into black smoked glass */}
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-0"
          style={{
            background:
              "linear-gradient(180deg, rgba(6,8,10,0) 42%, rgba(6,8,10,0.88) 88%, rgba(6,8,10,0.98) 100%)",
          }}
        />

        {/* Honest partial/empty swath label ONLY for real S1/IR chips */}
        {showPartialBadge && (
          <span className="pointer-events-none absolute left-3 top-3 rounded-full border border-[rgba(255,255,255,0.16)] bg-[rgba(6,8,10,0.72)] px-2 py-0.5 text-[10px] font-medium text-[#D9A85B]">
            Partial coverage
          </span>
        )}

        {/* Discreet close button */}
        <button
          type="button"
          onClick={onClose}
          aria-label="Close ROI card"
          className="absolute right-3 top-3 flex h-7 w-7 items-center justify-center rounded-full border border-[rgba(255,255,255,0.16)] bg-[rgba(6,8,10,0.58)] text-[#F2F4F7] transition-colors hover:bg-[rgba(6,8,10,0.82)]"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.6} />
        </button>
      </div>

      {/* Card Body */}
      <div className="flex flex-col gap-[14px] overflow-y-auto px-[18px] pb-[18px] pt-1">
        {/* Title & Coordinates */}
        <div className="min-w-0">
          <h2
            title={roi.name}
            className="truncate text-[17px] font-semibold leading-tight tracking-[-0.015em] text-[#F2F4F7]"
          >
            {shortRoiName(roi.name)}
          </h2>
          <p className="mt-1 truncate text-[11.5px] tabular-nums text-[#8E949E]">
            {formatCoordShort(roi.lat, roi.lon)} • {sectorLabel}
          </p>
        </div>

        {/* 2x2 KPI Grid */}
        <div className="grid grid-cols-2 gap-2">
          <div className="neton-kpi-tile px-3 py-2.5">
            <div
              className="text-[18px] font-semibold leading-tight tabular-nums"
              style={{ color: vesselsValue !== null ? "#4CC38A" : "#8E949E" }}
            >
              {vesselsValue !== null ? vesselsValue.toLocaleString("en-US") : "—"}
            </div>
            <div className="mt-0.5 text-[11px] text-[#8E949E]">Vessels</div>
          </div>

          <div className="neton-kpi-tile px-3 py-2.5">
            <div
              className="text-[18px] font-semibold leading-tight tabular-nums"
              style={{ color: berthsPct !== null ? "#D9A85B" : "#8E949E" }}
            >
              {berthsPct !== null ? `${berthsPct}%` : "—"}
            </div>
            <div className="mt-0.5 text-[11px] text-[#8E949E]">Berths</div>
          </div>

          <div className="neton-kpi-tile px-3 py-2.5">
            <div
              className="text-[18px] font-semibold leading-tight tabular-nums"
              style={{ color: nextPassText ? "#F2F4F7" : "#8E949E" }}
            >
              {nextPassText ?? "—"}
            </div>
            <div className="mt-0.5 text-[11px] text-[#8E949E]">{nextPassLabel}</div>
          </div>

          <div className="neton-kpi-tile px-3 py-2.5">
            <div
              className="text-[18px] font-semibold leading-tight tabular-nums"
              style={{ color: cloudColor }}
            >
              {cloudPct !== null ? `${cloudPct}%` : "—"}
            </div>
            <div className="mt-0.5 text-[11px] text-[#8E949E]">Cloud</div>
          </div>
        </div>

        {/* 7D Activity Trend */}
        <div>
          <div className="mb-1.5 text-[11px] text-[#8E949E]">7D Activity Trend</div>
          {sparkPaths ? (
            <svg
              viewBox={`0 0 ${sparkPaths.w} ${sparkPaths.h}`}
              className="block h-[42px] w-full overflow-visible"
              role="img"
              aria-label={`Activity trend across ${sparkValues.length} observations`}
            >
              <defs>
                <linearGradient id={gradientId} x1="0%" y1="0%" x2="100%" y2="0%">
                  <stop offset="0%" stopColor="#4CC38A" />
                  <stop offset="55%" stopColor="#D9A85B" />
                  <stop offset="100%" stopColor="#E5C17B" />
                </linearGradient>
                <linearGradient id={fillId} x1="0%" y1="0%" x2="0%" y2="100%">
                  <stop offset="0%" stopColor="#D9A85B" stopOpacity="0.24" />
                  <stop offset="100%" stopColor="#D9A85B" stopOpacity="0" />
                </linearGradient>
              </defs>
              <path d={sparkPaths.area} fill={`url(#${fillId})`} />
              <path
                d={sparkPaths.line}
                fill="none"
                stroke={`url(#${gradientId})`}
                strokeWidth="1.75"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          ) : (
            <div className="relative flex h-[34px] items-center justify-center">
              <div
                aria-hidden="true"
                className="w-full border-t border-dashed border-[rgba(255,255,255,0.12)]"
              />
              <span className="absolute bg-[#07090C] px-2 text-[10.5px] text-[#5F6670]">
                No trailing series
              </span>
            </div>
          )}
        </div>

        {/* Sensor Pills */}
        <div role="group" aria-label="Sensor preview mode" className="flex items-center gap-1.5">
          {(
            [
              { id: "s1", label: "S1" },
              { id: "s2", label: "S2" },
              { id: "ir", label: "IR" },
            ] as const
          ).map((pill) => {
            const active = sensorMode === pill.id;
            return (
              <button
                key={pill.id}
                type="button"
                aria-pressed={active}
                onClick={() => onSensorModeChange(pill.id)}
                className={`h-[26px] rounded-[6px] border px-3 text-[11px] font-medium tracking-wide transition-colors ${
                  active
                    ? "border-[rgba(217,168,91,0.55)] bg-[rgba(217,168,91,0.16)] text-[#E6BE7A]"
                    : "border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] text-[#8E949E] hover:border-[rgba(255,255,255,0.18)] hover:text-[#F2F4F7]"
                }`}
              >
                {pill.label}
              </button>
            );
          })}
        </div>

        {/* Primary CTA */}
        <button
          type="button"
          onClick={onInspect}
          className="h-[38px] w-full rounded-[8px] bg-[#FFFFFF] text-[13px] font-semibold text-[#0B0D0F] transition-colors hover:bg-[#E8EAED]"
        >
          Inspect ROI
        </button>
      </div>
    </aside>
  );
}
