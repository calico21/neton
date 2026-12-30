/**
 * Verified NASA GIBS WMTS (EPSG:3857) layer catalog for $0 global rolling coverage.
 *
 * All identifiers, TileMatrixSets, formats, and default dates were verified live against:
 * https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/1.0.0/WMTSCapabilities.xml
 *
 * Deprecated/stale layers explicitly avoided:
 * - VIIRS_SNPP_* (last date 2026-11-02)
 * - MODIS_Terra_* (last date 2026-12-02)
 * - VIIRS_SNPP_DayNightBand_ENCC (last date 2023-07-07)
 * - VIIRS_Black_Marble (static annual, 2016-01-01)
 */

import type { ChipDisplayMode } from "./chip_mosaic";

export type UnifiedSpectralMode =
  | "auto"
  | "rgb"
  | "swir"
  | "ir"
  | "night"
  | "sar"
  | "diff"
  | "base";

export type SpectralScope = "global" | "rois" | "static";

export interface GibsLayerSpec {
  layerId: string;
  label: string;
  tileMatrixSet: string;
  ext: "jpeg" | "png";
  maxLevel: number;
  usesBlackAlphaMask: boolean;
  credit: string;
}

export interface SpectralModeSpec {
  id: UnifiedSpectralMode;
  label: string;
  scope: SpectralScope;
  scopeLabel: string;
  gibs: GibsLayerSpec | null;
  chipMode: ChipDisplayMode | null;
}

const GIBS_TRUE_COLOR: GibsLayerSpec = {
  layerId: "VIIRS_NOAA20_CorrectedReflectance_TrueColor",
  label: "VIIRS NOAA-20 True Color",
  tileMatrixSet: "GoogleMapsCompatible_Level9",
  ext: "jpeg",
  maxLevel: 9,
  usesBlackAlphaMask: true,
  credit: "NASA GIBS · VIIRS NOAA-20 True Color (NRT)",
};

const GIBS_SWIR: GibsLayerSpec = {
  layerId: "VIIRS_NOAA20_CorrectedReflectance_BandsM11-I2-I1",
  label: "VIIRS NOAA-20 SWIR (M11-I2-I1)",
  tileMatrixSet: "GoogleMapsCompatible_Level9",
  ext: "jpeg",
  maxLevel: 9,
  usesBlackAlphaMask: true,
  credit: "NASA GIBS · VIIRS NOAA-20 SWIR M11-I2-I1 (NRT)",
};

const GIBS_IR: GibsLayerSpec = {
  layerId: "VIIRS_NOAA20_Brightness_Temp_BandI5_Day",
  label: "VIIRS NOAA-20 IR Band I5",
  tileMatrixSet: "GoogleMapsCompatible_Level9",
  ext: "png",
  maxLevel: 9,
  usesBlackAlphaMask: false,
  credit: "NASA GIBS · VIIRS NOAA-20 Brightness Temp I5 (NRT)",
};

const GIBS_NIGHT: GibsLayerSpec = {
  layerId: "VIIRS_NOAA20_DayNightBand_At_Sensor_Radiance",
  label: "VIIRS NOAA-20 Day/Night Band",
  tileMatrixSet: "GoogleMapsCompatible_Level8",
  ext: "png",
  maxLevel: 8,
  usesBlackAlphaMask: false,
  credit: "NASA GIBS · VIIRS NOAA-20 Nightlights (NRT)",
};

export const SPECTRAL_MODES: SpectralModeSpec[] = [
  {
    id: "auto",
    label: "Auto",
    scope: "global",
    scopeLabel: "Global",
    gibs: GIBS_TRUE_COLOR,
    chipMode: "auto",
  },
  {
    id: "rgb",
    label: "RGB",
    scope: "global",
    scopeLabel: "Global",
    gibs: GIBS_TRUE_COLOR,
    chipMode: "rgb",
  },
  {
    id: "swir",
    label: "SWIR",
    scope: "global",
    scopeLabel: "Global",
    gibs: GIBS_SWIR,
    chipMode: "swir",
  },
  {
    id: "ir",
    label: "IR",
    scope: "global",
    scopeLabel: "Global",
    gibs: GIBS_IR,
    chipMode: null,
  },
  {
    id: "night",
    label: "Night",
    scope: "global",
    scopeLabel: "Global",
    gibs: GIBS_NIGHT,
    chipMode: null,
  },
  {
    id: "sar",
    label: "SAR",
    scope: "rois",
    scopeLabel: "ROIs only",
    gibs: null,
    chipMode: "sar",
  },
  {
    id: "diff",
    label: "DIFF",
    scope: "rois",
    scopeLabel: "ROIs only",
    gibs: null,
    chipMode: "diff",
  },
  {
    id: "base",
    label: "Base",
    scope: "static",
    scopeLabel: "Static",
    gibs: null,
    chipMode: null,
  },
];

export const SPECTRAL_MODE_MAP: Record<UnifiedSpectralMode, SpectralModeSpec> = Object.fromEntries(
  SPECTRAL_MODES.map((m) => [m.id, m]),
) as Record<UnifiedSpectralMode, SpectralModeSpec>;

export function toUtcDateString(isoOrMs: string | number | null | undefined): string {
  const d = isoOrMs ? new Date(isoOrMs) : new Date();
  if (Number.isNaN(d.getTime())) {
    return new Date().toISOString().slice(0, 10);
  }
  return d.toISOString().slice(0, 10);
}

export function shiftDateDays(dateStr: string, deltaDays: number): string {
  const d = new Date(`${dateStr.slice(0, 10)}T12:00:00Z`);
  if (Number.isNaN(d.getTime())) {
    const fallback = new Date();
    fallback.setUTCDate(fallback.getUTCDate() + deltaDays);
    return fallback.toISOString().slice(0, 10);
  }
  d.setUTCDate(d.getUTCDate() + deltaDays);
  return d.toISOString().slice(0, 10);
}

/**
 * Returns `count` consecutive UTC dates sorted oldest -> newest ending at `anchorDateStr`.
 */
export function getRollingDates(anchorDateStr: string, count = 3): string[] {
  const out: string[] = [];
  for (let i = count - 1; i >= 0; i--) {
    out.push(shiftDateDays(anchorDateStr, -i));
  }
  return out;
}

export function buildGibsUrlTemplate(spec: GibsLayerSpec, dateStr: string): string {
  return `https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/${spec.layerId}/default/${dateStr}/${spec.tileMatrixSet}/{z}/{y}/{x}.${spec.ext}`;
}

/**
 * Probes a lightweight zoom-2 tile to determine whether `anchorDateStr` is already published
 * on GIBS, falling back cleanly by up to `maxFallbackDays` days.
 */
export async function probeEffectiveGibsDate(
  spec: GibsLayerSpec,
  anchorDateStr: string,
  maxFallbackDays = 2,
): Promise<string> {
  for (let offset = 0; offset <= maxFallbackDays; offset++) {
    const candidate = shiftDateDays(anchorDateStr, -offset);
    const probeUrl = `https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/${spec.layerId}/default/${candidate}/${spec.tileMatrixSet}/2/1/2.${spec.ext}`;
    try {
      const res = await fetch(probeUrl, { method: "HEAD" });
      if (res.ok) return candidate;
    } catch {
      // Network/CORS fallback continues silently
    }
  }
  return shiftDateDays(anchorDateStr, -1);
}
