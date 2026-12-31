/**
 * Verified NASA GIBS WMTS (EPSG:3857) layer catalog & unified satellite source matrix.
 *
 * All NASA GIBS identifiers, TileMatrixSets, formats, and active dates were verified live against:
 * https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/1.0.0/WMTSCapabilities.xml
 *
 * Deprecated/stale layers explicitly avoided:
 * - VIIRS_SNPP_* (404 / last date 2026-11-02)
 * - MODIS_Terra_* (last date 2026-12-02)
 * - VIIRS_SNPP_DayNightBand_ENCC (last date 2023-07-07)
 * - VIIRS_Black_Marble (static annual, 2016-01-01)
 */

import type { ChipDisplayMode } from "./chip_mosaic";

export type ImagerySource =
  | "auto"
  | "esri"
  | "s2"
  | "s1"
  | "landsat"
  | "gibs"
  | "r2";

export type UnifiedSpectralMode =
  | "auto"
  | "rgb"
  | "swir"
  | "ir"
  | "mndwi"
  | "ndvi"
  | "ndwi"
  | "thermal"
  | "sar"
  | "night"
  | "diff"
  | "base";

export type SpectralScope = "global" | "hires" | "rois" | "static";

export interface ImagerySourceSpec {
  id: ImagerySource;
  label: string;
  resolutionLabel: string;
  supportedModes: UnifiedSpectralMode[];
  defaultMode: UnifiedSpectralMode;
  description: string;
}

export const IMAGERY_SOURCES: ImagerySourceSpec[] = [
  {
    id: "auto",
    label: "Smart LOD",
    resolutionLabel: "Auto-LOD",
    supportedModes: ["auto", "rgb", "swir", "ir", "mndwi", "ndvi", "ndwi", "thermal", "sar", "night", "diff"],
    defaultMode: "auto",
    description: "Automatic LOD cascade: GIBS -> MPC 10m -> Esri static",
  },
  {
    id: "esri",
    label: "Esri",
    resolutionLabel: "Static ≤1m",
    supportedModes: ["rgb"],
    defaultMode: "rgb",
    description: "Esri World Imagery static basemap (optional anomaly Change overlay)",
  },
  {
    id: "s2",
    label: "S2",
    resolutionLabel: "10m",
    supportedModes: ["rgb", "swir", "ir", "mndwi", "ndvi", "ndwi"],
    defaultMode: "rgb",
    description: "Sentinel-2 L2A (Microsoft Planetary Computer, 10 m)",
  },
  {
    id: "s1",
    label: "S1",
    resolutionLabel: "10–20m",
    supportedModes: ["sar"],
    defaultMode: "sar",
    description: "Sentinel-1 RTC dual-pol SAR VV/VH/VV-VH (Planetary Computer)",
  },
  {
    id: "landsat",
    label: "Landsat",
    resolutionLabel: "30m / 100m TIR",
    supportedModes: ["rgb", "swir", "ir", "thermal"],
    defaultMode: "rgb",
    description: "Landsat 8/9 C2 L2 (Planetary Computer, optical 30 m & lwir11 100 m)",
  },
  {
    id: "gibs",
    label: "GIBS",
    resolutionLabel: "375m",
    supportedModes: ["rgb", "swir", "ir", "night"],
    defaultMode: "rgb",
    description: "NASA GIBS VIIRS NOAA-20 daily rolling global mosaic",
  },
  {
    id: "r2",
    label: "R2",
    resolutionLabel: "R2 SHA-256",
    supportedModes: ["auto", "rgb", "swir", "sar", "diff"],
    defaultMode: "auto",
    description: "Verified bitemporal ROI chips stored in Cloudflare R2",
  },
];

export const IMAGERY_SOURCE_MAP: Record<ImagerySource, ImagerySourceSpec> = Object.fromEntries(
  IMAGERY_SOURCES.map((s) => [s.id, s]),
) as Record<ImagerySource, ImagerySourceSpec>;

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
  shortLabel: string;
  scope: SpectralScope;
  scopeLabel: string;
  gibs: GibsLayerSpec | null;
  chipMode: ChipDisplayMode | null;
  mpcCollectionHint: "sentinel-2-l2a" | "sentinel-1-rtc" | "landsat-c2-l2" | null;
  availableHint: string;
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
    label: "Best",
    shortLabel: "Best",
    scope: "global",
    scopeLabel: "Global",
    gibs: GIBS_TRUE_COLOR,
    chipMode: "auto",
    mpcCollectionHint: "sentinel-2-l2a",
    availableHint: "Available in Smart LOD and R2",
  },
  {
    id: "rgb",
    label: "RGB",
    shortLabel: "RGB",
    scope: "global",
    scopeLabel: "Global",
    gibs: GIBS_TRUE_COLOR,
    chipMode: "rgb",
    mpcCollectionHint: "sentinel-2-l2a",
    availableHint: "Available in Auto, Esri, S2, Landsat, GIBS, R2",
  },
  {
    id: "swir",
    label: "SWIR",
    shortLabel: "SWIR",
    scope: "global",
    scopeLabel: "Global",
    gibs: GIBS_SWIR,
    chipMode: "swir",
    mpcCollectionHint: "sentinel-2-l2a",
    availableHint: "Available in Auto, S2, Landsat, GIBS, R2",
  },
  {
    id: "ir",
    label: "IR",
    shortLabel: "IR",
    scope: "global",
    scopeLabel: "Global",
    gibs: GIBS_IR,
    chipMode: null,
    mpcCollectionHint: "sentinel-2-l2a",
    availableHint: "Available in Auto, S2, Landsat, GIBS",
  },
  {
    id: "mndwi",
    label: "MNDWI",
    shortLabel: "MNDWI",
    scope: "hires",
    scopeLabel: "S2 10m",
    gibs: null,
    chipMode: null,
    mpcCollectionHint: "sentinel-2-l2a",
    availableHint: "Sentinel-2 L2A (B03-B11)/(B03+B11) water index",
  },
  {
    id: "ndvi",
    label: "NDVI",
    shortLabel: "NDVI",
    scope: "hires",
    scopeLabel: "S2 10m",
    gibs: null,
    chipMode: null,
    mpcCollectionHint: "sentinel-2-l2a",
    availableHint: "Sentinel-2 L2A (B08-B04)/(B08+B04) vegetation index",
  },
  {
    id: "ndwi",
    label: "NDWI",
    shortLabel: "NDWI",
    scope: "hires",
    scopeLabel: "S2 10m",
    gibs: null,
    chipMode: null,
    mpcCollectionHint: "sentinel-2-l2a",
    availableHint: "Sentinel-2 L2A (B03-B08)/(B03+B08) surface water index",
  },
  {
    id: "thermal",
    label: "Thermal",
    shortLabel: "Therm",
    scope: "hires",
    scopeLabel: "Landsat TIR",
    gibs: null,
    chipMode: null,
    mpcCollectionHint: "landsat-c2-l2",
    availableHint: "Landsat 8/9 C2 L2 lwir11 thermal infrared (100 m)",
  },
  {
    id: "sar",
    label: "SAR",
    shortLabel: "SAR",
    scope: "hires",
    scopeLabel: "S1 RTC",
    gibs: null,
    chipMode: "sar",
    mpcCollectionHint: "sentinel-1-rtc",
    availableHint: "Sentinel-1 RTC VV/VH radar (Auto, S1 SAR, R2)",
  },
  {
    id: "night",
    label: "Night",
    shortLabel: "Night",
    scope: "global",
    scopeLabel: "Global",
    gibs: GIBS_NIGHT,
    chipMode: null,
    mpcCollectionHint: null,
    availableHint: "NASA GIBS VIIRS NOAA-20 Day/Night Band (Auto, GIBS)",
  },
  {
    id: "diff",
    label: "DIFF",
    shortLabel: "DIFF",
    scope: "rois",
    scopeLabel: "ROIs only",
    gibs: null,
    chipMode: "diff",
    mpcCollectionHint: null,
    availableHint: "Bitemporal T_t - T_t-1 chips (Auto, R2, or Esri Change overlay)",
  },
];

const BASE_FALLBACK_SPEC: SpectralModeSpec = {
  id: "base",
  label: "Base",
  shortLabel: "Base",
  scope: "static",
  scopeLabel: "Static",
  gibs: null,
  chipMode: null,
  mpcCollectionHint: null,
  availableHint: "Esri World Imagery static basemap",
};

export const SPECTRAL_MODE_MAP: Record<UnifiedSpectralMode, SpectralModeSpec> = {
  ...(Object.fromEntries(SPECTRAL_MODES.map((m) => [m.id, m])) as Record<
    UnifiedSpectralMode,
    SpectralModeSpec
  >),
  base: BASE_FALLBACK_SPEC,
};

export function isModeSupportedBySource(
  source: ImagerySource,
  mode: UnifiedSpectralMode,
): boolean {
  return IMAGERY_SOURCE_MAP[source].supportedModes.includes(mode);
}

export function getDefaultModeForSource(source: ImagerySource): UnifiedSpectralMode {
  return IMAGERY_SOURCE_MAP[source].defaultMode;
}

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
