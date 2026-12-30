/**
 * Temporal satellite chip mosaicking & nodata transparency processor.
 *
 * Guarantees:
 * - Chronological stacking (oldest -> newest) so the newest capture always covers overlap areas.
 * - Auto/Clear mode deprioritizes heavily clouded/occluded optical scenes beneath clear optical
 *   or cloud-piercing SAR captures while keeping older clear footprints visible everywhere else.
 * - Edge-connected flood-fill strips pure black/white nodata borders into alpha=0 so partial
 *   swaths (e.g. Sentinel-1 edges) never paint opaque patches over older scenes or the basemap.
 */

import { resolveArtifactUrl } from "@/lib/data_client";
import type { ChipArtifact, ChipManifestPayload } from "@/lib/types";

export type ChipDisplayMode = "auto" | "rgb" | "swir" | "sar" | "diff";
export type LayerPriority = "newest" | "detail";

export interface MosaicLayerEntry {
  id: string;
  roiId: string;
  sensor: string;
  band: "rgb" | "swir" | "sar_vv" | "diff";
  relPath: string;
  url: string;
  bbox: [number, number, number, number]; // [west, south, east, north]
  acquiredAtUtc: string;
  acquiredMs: number;
  cloudFraction: number | null;
  opticalOccluded: boolean;
  tier: number; // 0 = occluded optical fallback, 1 = clear optical / SAR / diff
  isDiff: boolean;
  fallbackLabel: "SAR fallback" | "SWIR fallback" | null;
  ageDeltaDays: number | null;
}

const CLOUD_OCCLUDED_THRESHOLD = 0.4;

function parseMs(iso: string | null | undefined): number {
  if (!iso) return 0;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? ms : 0;
}

function isCloudyOptical(chip: ChipArtifact): boolean {
  if (chip.sensor === "SAR_C") return false;
  if (chip.optical_occluded) return true;
  if (chip.cloud_fraction !== null && chip.cloud_fraction > CLOUD_OCCLUDED_THRESHOLD) {
    return true;
  }
  return false;
}

/**
 * Computes smooth GIBS LOD alpha multiplier so coarse 375m VIIRS tiles fade out cleanly
 * between 1,800 km and 380 km altitude, uncovering Esri World Imagery without pixelation.
 */
export function computeGibsLodAlpha(altMeters: number): number {
  const FADE_START_M = 1_800_000;
  const FADE_END_M = 380_000;
  if (altMeters >= FADE_START_M) return 1.0;
  if (altMeters <= FADE_END_M) return 0.0;
  return (altMeters - FADE_END_M) / (FADE_START_M - FADE_END_M);
}

/**
 * Resolves ordered mosaic entries from bottom (oldest / occluded) to top (newest / clearest).
 *
 * Honesty rules:
 * - In `rgb` mode, NEVER silently substitute SWIR or SAR for RGB.
 * - In `auto` mode, explicitly tags `SWIR fallback` or `SAR fallback` when optical is occluded.
 * - In `newest` priority, hides chips older than `gibsEffectiveDate` unless zoomed < 400 km.
 */
export function resolveMosaicEntries(
  chips: ChipManifestPayload | null | undefined,
  mode: ChipDisplayMode,
  options?: {
    liveMode?: boolean;
    tVCutoff?: string | null;
    tKCutoff?: string | null;
    priority?: LayerPriority;
    gibsEffectiveDate?: string | null;
    cameraAltMeters?: number;
  },
): MosaicLayerEntry[] {
  if (!chips) return [];

  const liveMode = options?.liveMode !== false;
  const tKMs = liveMode || !options?.tKCutoff ? Number.POSITIVE_INFINITY : parseMs(options.tKCutoff);
  const tVMs = liveMode || !options?.tVCutoff ? Number.POSITIVE_INFINITY : parseMs(options.tVCutoff);
  const priority: LayerPriority = options?.priority ?? "detail";
  const gibsMs = options?.gibsEffectiveDate
    ? Date.parse(`${options.gibsEffectiveDate.slice(0, 10)}T00:00:00Z`)
    : null;
  const zoomedInClose = (options?.cameraAltMeters ?? Number.POSITIVE_INFINITY) < 400_000;

  // Track which ROIs have occluded latest optical so SAR chips can be labeled accurately as fallback
  const occludedOpticalRois = new Set<string>();
  for (const [roiId, pairs] of Object.entries(chips.pairs_by_roi || {})) {
    for (const pair of pairs) {
      if (pair.sensor !== "SAR_C" && isCloudyOptical(pair.latest_chip)) {
        occludedOpticalRois.add(roiId);
      }
    }
  }

  const computeDeltaDays = (acqMs: number): number | null => {
    if (gibsMs === null || !Number.isFinite(gibsMs) || acqMs <= 0) return null;
    return Math.round((acqMs - gibsMs) / 86_400_000);
  };

  const entries: MosaicLayerEntry[] = [];

  if (mode === "diff") {
    for (const [roiId, pairs] of Object.entries(chips.pairs_by_roi || {})) {
      for (const pair of pairs) {
        const diffPath =
          pair.diff_overlay_path ||
          pair.latest_chip.overlay_paths.diff ||
          pair.previous_chip.overlay_paths.diff;
        if (!diffPath) continue;

        const ingMs = parseMs(pair.latest_chip.ingested_at_utc);
        const acqMs = parseMs(pair.latest_chip.acquired_at_utc);
        if (!liveMode && (ingMs > tKMs || acqMs > tVMs)) continue;

        const bbox = pair.latest_chip.bbox;
        if (!Array.isArray(bbox) || bbox.length !== 4) continue;

        entries.push({
          id: `diff:${roiId}:${pair.sensor}:${pair.latest_chip.chip_id}`,
          roiId,
          sensor: pair.sensor,
          band: "diff",
          relPath: diffPath,
          url: resolveArtifactUrl(diffPath),
          bbox,
          acquiredAtUtc: pair.latest_chip.acquired_at_utc,
          acquiredMs: acqMs,
          cloudFraction: pair.latest_chip.cloud_fraction,
          opticalOccluded: pair.optical_occluded,
          tier: pair.sensor === "SAR_C" ? 1 : isCloudyOptical(pair.latest_chip) ? 0 : 1,
          isDiff: true,
          fallbackLabel:
            pair.sensor === "SAR_C" && occludedOpticalRois.has(roiId) ? "SAR fallback" : null,
          ageDeltaDays: computeDeltaDays(acqMs),
        });
      }
    }
  } else {
    for (const chip of Object.values(chips.chips_by_id || {})) {
      const ingMs = parseMs(chip.ingested_at_utc);
      const acqMs = parseMs(chip.acquired_at_utc);
      if (!liveMode && (ingMs > tKMs || acqMs > tVMs)) continue;

      const deltaDays = computeDeltaDays(acqMs);
      // In "newest" priority, never cover a newer global GIBS pass with an older R2 chip
      // unless the user zooms in close (< 400 km) to inspect high-res ROI detail.
      if (
        priority === "newest" &&
        mode !== "sar" &&
        !zoomedInClose &&
        deltaDays !== null &&
        deltaDays < 0
      ) {
        continue;
      }

      const bbox = chip.bbox;
      if (!Array.isArray(bbox) || bbox.length !== 4) continue;

      const overlays = chip.overlay_paths || {};
      let selectedBand: "rgb" | "swir" | "sar_vv" | null = null;
      let tier = 1;
      let fallbackLabel: MosaicLayerEntry["fallbackLabel"] = null;

      if (mode === "rgb") {
        // Strict RGB honesty: never silently substitute SWIR or SAR.
        if (overlays.rgb) {
          selectedBand = "rgb";
          tier = isCloudyOptical(chip) ? 0 : 1;
        }
      } else if (mode === "swir") {
        if (overlays.swir) {
          selectedBand = "swir";
          tier = 1;
        }
      } else if (mode === "sar") {
        if (overlays.sar_vv) {
          selectedBand = "sar_vv";
          tier = 1;
        }
      } else {
        // auto: prioritize clear RGB, allow cloud-piercing SAR above cloudy optical
        // with explicit fallback labels so the analyst always sees what band is displayed.
        const cloudy = isCloudyOptical(chip);
        if (chip.sensor === "SAR_C" && overlays.sar_vv) {
          selectedBand = "sar_vv";
          tier = 1;
          fallbackLabel = occludedOpticalRois.has(chip.roi_id) ? "SAR fallback" : null;
        } else if (!cloudy && overlays.rgb) {
          selectedBand = "rgb";
          tier = 1;
        } else if (cloudy && overlays.swir) {
          selectedBand = "swir";
          tier = 0;
          fallbackLabel = "SWIR fallback";
        } else if (overlays.rgb) {
          selectedBand = "rgb";
          tier = cloudy ? 0 : 1;
        } else if (overlays.swir) {
          selectedBand = "swir";
          tier = cloudy ? 0 : 1;
          fallbackLabel = cloudy ? "SWIR fallback" : null;
        } else if (overlays.sar_vv) {
          selectedBand = "sar_vv";
          tier = 1;
          fallbackLabel = occludedOpticalRois.has(chip.roi_id) ? "SAR fallback" : null;
        }
      }

      if (!selectedBand) continue;
      const relPath = overlays[selectedBand];
      if (!relPath) continue;

      entries.push({
        id: `chip:${chip.chip_id}:${selectedBand}`,
        roiId: chip.roi_id,
        sensor: chip.sensor,
        band: selectedBand,
        relPath,
        url: resolveArtifactUrl(relPath),
        bbox,
        acquiredAtUtc: chip.acquired_at_utc,
        acquiredMs: acqMs,
        cloudFraction: chip.cloud_fraction,
        opticalOccluded: chip.optical_occluded,
        tier,
        isDiff: false,
        fallbackLabel,
        ageDeltaDays: deltaDays,
      });
    }
  }

  // Sort ascending: bottom (oldest / tier 0) -> top (newest / tier 1)
  entries.sort((a, b) => {
    if (priority === "detail" && mode === "auto" && a.tier !== b.tier) {
      return a.tier - b.tier;
    }
    if (a.acquiredMs !== b.acquiredMs) {
      return a.acquiredMs - b.acquiredMs;
    }
    if (a.sensor !== b.sensor) {
      return a.sensor === "SAR_C" ? 1 : -1;
    }
    return a.id.localeCompare(b.id);
  });

  return entries;
}

export interface ProcessedChipImage {
  dataUrl: string;
  width: number;
  height: number;
  strippedPct: number;
}

const processedCache = new Map<string, Promise<ProcessedChipImage | null>>();

function isBlackNoData(r: number, g: number, b: number, threshold: number): boolean {
  return r <= threshold && g <= threshold && b <= threshold;
}

function isWhiteNoData(r: number, g: number, b: number): boolean {
  return r >= 252 && g >= 252 && b >= 252;
}

/**
 * Loads a chip image via CORS, flood-fills edge-connected nodata borders to alpha=0,
 * and returns a cached PNG data URL ready for Cesium SingleTileImageryProvider.
 */
export function loadTransparentChipImage(
  url: string,
  band: MosaicLayerEntry["band"],
): Promise<ProcessedChipImage | null> {
  const cacheKey = `${band}:${url}`;
  const existing = processedCache.get(cacheKey);
  if (existing) return existing;

  const task = new Promise<ProcessedChipImage | null>((resolve) => {
    if (typeof window === "undefined") {
      resolve(null);
      return;
    }

    const img = new Image();
    img.crossOrigin = "anonymous";
    img.decoding = "async";

    img.onload = () => {
      try {
        const w = img.naturalWidth || 256;
        const h = img.naturalHeight || 256;
        const canvas = document.createElement("canvas");
        canvas.width = w;
        canvas.height = h;
        const ctx = canvas.getContext("2d", { willReadFrequently: true });
        if (!ctx) {
          resolve({ dataUrl: url, width: w, height: h, strippedPct: 0 });
          return;
        }
        ctx.drawImage(img, 0, 0, w, h);

        const imageData = ctx.getImageData(0, 0, w, h);
        const data = imageData.data;
        const total = w * h;
        const visited = new Uint8Array(total);
        const stack = new Int32Array(total);
        let top = 0;

        // Thresholds: SAR swath black voids tolerate slight WebP compression noise (<=8).
        // Optical/SWIR edge nodata stays conservative (<=4). Diff preserves subtle deltas (<=2).
        const blackThr = band === "sar_vv" ? 8 : band === "diff" ? 2 : 4;
        const allowWhiteEdgeStrip = band === "swir"; // Never strip real bright white clouds in RGB

        const pushIfNoData = (idx: number) => {
          if (visited[idx]) return;
          const p = idx * 4;
          const r = data[p];
          const g = data[p + 1];
          const b = data[p + 2];
          if (isBlackNoData(r, g, b, blackThr) || (allowWhiteEdgeStrip && isWhiteNoData(r, g, b))) {
            visited[idx] = 1;
            stack[top++] = idx;
          }
        };

        // Seed flood fill strictly from perimeter pixels so valid dark water inside scenes stays intact
        for (let x = 0; x < w; x++) {
          pushIfNoData(x);
          pushIfNoData((h - 1) * w + x);
        }
        for (let y = 1; y < h - 1; y++) {
          pushIfNoData(y * w);
          pushIfNoData(y * w + (w - 1));
        }

        let stripped = 0;
        while (top > 0) {
          const idx = stack[--top];
          const p = idx * 4;
          data[p + 3] = 0; // transparent nodata pixel
          stripped++;

          const x = idx % w;
          const y = (idx - x) / w;
          if (x > 0) pushIfNoData(idx - 1);
          if (x + 1 < w) pushIfNoData(idx + 1);
          if (y > 0) pushIfNoData(idx - w);
          if (y + 1 < h) pushIfNoData(idx + w);
        }

        if (stripped > 0) {
          ctx.putImageData(imageData, 0, 0);
          resolve({
            dataUrl: canvas.toDataURL("image/png"),
            width: w,
            height: h,
            strippedPct: (stripped / total) * 100,
          });
        } else {
          resolve({ dataUrl: url, width: w, height: h, strippedPct: 0 });
        }
      } catch {
        // Canvas tainted or readback unavailable — fall back cleanly to original URL
        resolve({ dataUrl: url, width: img.naturalWidth || 256, height: img.naturalHeight || 256, strippedPct: 0 });
      }
    };

    img.onerror = () => {
      processedCache.delete(cacheKey);
      resolve(null);
    };

    img.src = url;
  });

  processedCache.set(cacheKey, task);
  return task;
}

/**
 * Loads an R2 DIFF chip image and makes neutral/unchanged pixels transparent so only
 * anomalous change pixels draw on top of the high-resolution Esri basemap.
 */
export function loadAnomalyDiffImage(url: string): Promise<ProcessedChipImage | null> {
  const cacheKey = `anomaly_diff:${url}`;
  const existing = processedCache.get(cacheKey);
  if (existing) return existing;

  const task = new Promise<ProcessedChipImage | null>((resolve) => {
    if (typeof window === "undefined") {
      resolve(null);
      return;
    }

    const img = new Image();
    img.crossOrigin = "anonymous";
    img.decoding = "async";

    img.onload = () => {
      try {
        const w = img.naturalWidth || 256;
        const h = img.naturalHeight || 256;
        const canvas = document.createElement("canvas");
        canvas.width = w;
        canvas.height = h;
        const ctx = canvas.getContext("2d", { willReadFrequently: true });
        if (!ctx) {
          resolve({ dataUrl: url, width: w, height: h, strippedPct: 0 });
          return;
        }
        ctx.drawImage(img, 0, 0, w, h);

        const imageData = ctx.getImageData(0, 0, w, h);
        const data = imageData.data;
        const total = w * h;
        let stripped = 0;

        for (let i = 0; i < total; i++) {
          const p = i * 4;
          const r = data[p];
          const g = data[p + 1];
          const b = data[p + 2];
          const maxC = Math.max(r, g, b);
          const minC = Math.min(r, g, b);
          const chroma = maxC - minC;
          // Transparentize near-black nodata and neutral grey/low-chroma unchanged pixels
          if (maxC <= 18 || chroma < 38) {
            data[p + 3] = 0;
            stripped++;
          } else {
            // Boost clarity slightly on real anomaly pixels without flooding base map
            data[p + 3] = Math.min(230, Math.round(90 + chroma * 0.9));
          }
        }

        ctx.putImageData(imageData, 0, 0);
        resolve({
          dataUrl: canvas.toDataURL("image/png"),
          width: w,
          height: h,
          strippedPct: (stripped / total) * 100,
        });
      } catch {
        resolve({
          dataUrl: url,
          width: img.naturalWidth || 256,
          height: img.naturalHeight || 256,
          strippedPct: 0,
        });
      }
    };

    img.onerror = () => {
      processedCache.delete(cacheKey);
      resolve(null);
    };

    img.src = url;
  });

  processedCache.set(cacheKey, task);
  return task;
}

/**
 * Computes a camera destination framing an ROI bbox in the unobstructed map viewport
 * (offsetting subtly for open left/right docked panels so the ROI sits dead-center in free space).
 */
export function computeBboxFlyToTarget(params: {
  bbox: [number, number, number, number];
  leftInsetPx?: number;
  rightInsetPx?: number;
  viewportWidthPx?: number;
  minAltMeters?: number;
}): { lon: number; lat: number; altMeters: number } {
  const {
    bbox: [west, south, east, north],
    leftInsetPx = 0,
    rightInsetPx = 0,
    viewportWidthPx = 1440,
    minAltMeters = 45_000,
  } = params;

  const centerLat = (south + north) / 2;
  const centerLon = (west + east) / 2;
  const latSpanDeg = Math.max(0.05, Math.abs(north - south));
  const lonSpanDeg = Math.max(0.05, Math.abs(east - west));
  const cosLat = Math.max(0.2, Math.cos((centerLat * Math.PI) / 180));

  const heightMeters = latSpanDeg * 111_320;
  const widthMeters = lonSpanDeg * 111_320 * cosLat;
  // Frame with generous breathing margin (~2.35x ROI span) so surrounding coastline/context shows
  const maxSpan = Math.max(heightMeters, widthMeters);
  const altMeters = Math.max(minAltMeters, Math.min(2_500_000, maxSpan * 2.45));

  // Shift target longitude slightly opposite the panel imbalance so ROI centers in free map canvas
  const imbalanceFrac = (rightInsetPx - leftInsetPx) / Math.max(400, viewportWidthPx);
  const lonOffsetDeg = imbalanceFrac * (lonSpanDeg * 1.45);

  return {
    lon: centerLon + lonOffsetDeg,
    lat: centerLat,
    altMeters,
  };
}
