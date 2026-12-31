/**
 * Single source of truth for all Cesium / WebGL visual parameters.
 * Implements "Cartographic Slate Observatory" — restrained matte earth canvas,
 * strict 2-tier ROI hierarchy, greedy label collision budget, hairline orbits,
 * crisp non-glow arcs, and close-range GSD auto-fade.
 */

import { NETON_CATEGORY_COLORS, NETON_CHANNEL_COLORS, NETON_PALETTE } from "@/design/tokens";
import type { AtlasCategory, AtlasChannel } from "@/lib/types";

export const GLOBE_THEME = {
  scene: {
    backgroundColor: NETON_PALETTE.canvas,
    globeBaseColor: "#11161E",
    fogDensity: 0.00012,
    skyAtmosphereSaturationShift: -0.72,
    skyAtmosphereBrightnessShift: -0.42,
    minimumZoomDistance: 500,
    maximumZoomDistance: 42_000_000,
  },

  basemap: {
    esri: {
      brightness: 0.72,
      contrast: 1.06,
      saturation: 0.42,
    },
    gibs: {
      brightness: 0.74,
      contrast: 1.06,
      saturation: 0.48,
      maxAlpha: 0.86,
      polarFadeNotice: true,
    },
    labels: {
      // Softened Esri reference labels so ROI labels win cleanly
      defaultAlpha: 0.24,
      chipZoomAlpha: 0.16,
    },
    coastlines: {
      color: "#364152",
      width: 0.85,
    },
    chipCloseRangeFade: {
      // In Auto mode, fade coarse R2 chips when camera m/px < chipGsd / divisor
      autoFadeRatio: 6,
      minFadedAlpha: 0.14,
    },
  },

  categories: NETON_CATEGORY_COLORS as Record<AtlasCategory, string>,
  channels: NETON_CHANNEL_COLORS as Record<AtlasChannel, string>,

  roi: {
    activeChip: {
      pixelSize: 7.0,
      outlineColor: NETON_PALETTE.canvas,
      outlineWidth: 1.4,
    },
    atlas: {
      sizeImp5: 5.2,
      sizeImp4: 4.4,
      sizeDefault: 3.6,
      alpha: 0.8,
      outlineColor: NETON_PALETTE.canvas,
      outlineWidth: 0.8,
    },
    selected: {
      minPixelSize: 9.0,
      outlineColor: NETON_PALETTE.inkPrimary,
      outlineWidth: 2.0,
    },
    alerted: {
      pixelSize: 7.8,
      outlineColor: NETON_PALETTE.crit,
      outlineWidth: 1.8,
    },
    dimmedAlpha: 0.16,
    shockSeedColor: NETON_PALETTE.crit,
    shockHighColor: "#D4726A",
    shockMedColor: "#CFA45E",
    bboxSelectedColor: NETON_PALETTE.inkPrimary,
    bboxHoverColor: NETON_PALETTE.inkSecondary,
    bboxSelectedWidth: 1.4,
    bboxHoverWidth: 1.0,
  },

  labels: {
    // Hard screen-space label budgets enforced by greedy AABB declutter on moveEnd
    maxGlobal: 12, // alt > 10,000 km
    maxRegional: 28, // 3,000 km < alt <= 10,000 km
    maxLocal: 45, // alt <= 3,000 km
    padX: 14,
    padY: 6,
    fontSelected: "600 11.5px 'IBM Plex Sans', ui-sans-serif, sans-serif",
    fontActive: "500 11px 'IBM Plex Sans', ui-sans-serif, sans-serif",
    fontAtlas: "400 11px 'IBM Plex Sans', ui-sans-serif, sans-serif",
    fillPrimary: "#E8ECF1",
    fillDefault: "#DFE5EE",
    fillShock: "#F0CFA0",
    outlineColor: "#0E1115",
    outlineWidth: 2.6,
    pixelOffsetY: -10,
  },

  arcs: {
    restAlpha: 0.22,
    restWidthBase: 0.75,
    restWidthScale: 0.85,
    dimmedAlpha: 0.05,
    dimmedWidth: 0.65,
    upstreamColor: "#C99D5B",
    downstreamColor: "#74AE82",
    focusAlpha: 0.88,
    focusWidthBase: 1.5,
    focusWidthScale: 1.4,
    shockHighColor: "#D4726A",
    shockMedColor: "#CFA45E",
    shockWidthBase: 1.5,
    shockWidthScale: 2.2,
    dashLengthMaritime: 16,
    dashLengthAir: 20,
  },

  orbits: {
    restWidthPast: 0.6,
    restAlphaPast: 0.11,
    restWidthFuture: 0.55,
    restAlphaFuture: 0.07,
    selectedWidthPast: 1.5,
    selectedAlphaPast: 0.82,
    selectedWidthFuture: 1.25,
    selectedAlphaFuture: 0.56,
    dashLength: 14,
  },

  subsea: {
    color: "#4D96A8",
    alpha: 0.3,
    width: 0.75,
  },

  hazards: {
    usgsMajor: "#D4726A",
    usgsMid: "#C99259",
    usgsMinor: "#C7B26A",
    eonetVolcano: "#D4726A",
    eonetFire: "#CC8C52",
    eonetOther: "#6E9EC4",
    outlineColor: NETON_PALETTE.canvas,
    majorPixelSize: 6.2,
    minorPixelSize: 4.2,
    majorFillAlpha: 0.08,
    minorFillAlpha: 0.04,
    majorOutlineAlpha: 0.55,
    minorOutlineAlpha: 0.35,
    outerRingAlpha: 0.24,
  },

  sensors: {
    SAR_C: "#6E9EC4",
    OPTICAL_MSI: "#74AE82",
    THERMAL_TIRS: "#C99D5B",
    ATMOS_TROPOMI: "#9E8CB0",
    VIIRS_THERMAL: "#BF8562",
  },

  measure: {
    color: NETON_PALETTE.inkPrimary,
    previewColor: NETON_PALETTE.accent,
    labelBg: NETON_PALETTE.surface,
  },

  vision: {
    masks: {
      water_navigable: { stroke: "#5882A1", fillAlpha: 0.04 },
      anchorage_zone: { stroke: "#64A19E", fillAlpha: 0.05, dashed: true },
      berth_slot: { stroke: "#74AE82", fillAlpha: 0.12 },
      industrial_unit: { stroke: "#C99D5B", fillAlpha: 0.07 },
      flare_zone: { stroke: "#BF8562", fillAlpha: 0.14 },
      ref_ring: { stroke: "#838E9E", fillAlpha: 0.0, dashed: true },
      expansion_buffer: { stroke: "#9E8CB0", fillAlpha: 0.05, dashed: true },
      pit_active_zone: { stroke: "#D4726A", fillAlpha: 0.07 },
    } as Record<string, { stroke: string; fillAlpha: number; dashed?: boolean }>,
    detectors: {
      berth_occupancy: "#74AE82",
      vessel_os_cfar: "#6E9EC4",
      thermal_flaring: "#BF8562",
      structural_mining_change: "#9E8CB0",
      tier2_embedding_drift: "#C99D5B",
    } as Record<string, string>,
  },
} as const;

/**
 * Derive a concise map label from a verbose ROI name so Persian Gulf / Suez
 * remain clean and readable without losing the full name in the Inspector/DOM.
 */
export function compactRoiMapLabel(name: string): string {
  const withoutParens = name.split(" (")[0].trim();
  const short = withoutParens.split(" / ")[0].trim();
  if (short.length <= 20) return short;
  const cleaned = short
    .replace(
      /\b(Refining|Export|Terminal|Complex|Approach|International|Port of|Strait of|Petroline|Crude|Center|Centre|Space|Plant|Fab|Flash|Manufacturing|Processing|Facility)\b/gi,
      "",
    )
    .replace(/\s+/g, " ")
    .trim();
  if (cleaned.length <= 20) return cleaned || short.slice(0, 20);
  // Truncate cleanly at a word boundary — never chop mid-word
  const cut = cleaned.slice(0, 20);
  const lastSpace = cut.lastIndexOf(" ");
  return (lastSpace >= 8 ? cut.slice(0, lastSpace) : cut).trim();
}
