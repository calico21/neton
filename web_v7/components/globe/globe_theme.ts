/**
 * Single source of truth for Cesium / WebGL visual parameters.
 * Replicates the reference visual direction:
 * - Natural color satellite globe WITHOUT clouds by default (Esri World Imagery)
 * - Subtle coastlines & slate-blue limb atmosphere
 * - ZERO fixed text labels on the globe & ZERO connection legend
 * - Dense harmonic multi-color 294-arc network (ocean trunks vs regional links)
 * - Monochrome minimalist satellites with ultra-thin dashed orbits
 * - Real 3D projected ground squares + exactly 4 pyramid edge lines for active satellites
 */

import { NETON_CATEGORY_COLORS, NETON_CHANNEL_COLORS } from "@/design/tokens";
import type { AtlasCategory, AtlasChannel } from "@/lib/types";

export const GLOBE_THEME = {
  scene: {
    backgroundColor: "#050709",
    globeBaseColor: "#091524",
    fogDensity: 0.00008,
    skyAtmosphereSaturationShift: -0.2,
    skyAtmosphereBrightnessShift: -0.18,
    skyAtmosphereHueShift: 0.0,
    minimumZoomDistance: 500,
    maximumZoomDistance: 42_000_000,
  },

  basemap: {
    esri: {
      // Deep navy natural oceans, muted olive Europe, warm readable Sahara
      brightness: 0.74,
      contrast: 1.15,
      saturation: 0.8,
      gamma: 1.06,
    },
    gibs: {
      // Optional cloud/NRT layer (OFF by default — enabled explicitly in Layers popover)
      brightness: 0.76,
      contrast: 1.08,
      saturation: 0.76,
      maxAlpha: 0.82,
    },
    labels: {
      // Zero fixed reference labels on the globe
      defaultAlpha: 0.0,
      chipZoomAlpha: 0.0,
    },
    coastlines: {
      color: "#FFFFFF",
      alpha: 0.18,
      width: 0.7,
    },
    chipCloseRangeFade: {
      autoFadeRatio: 6,
      minFadedAlpha: 0.14,
    },
  },

  categories: NETON_CATEGORY_COLORS as Record<AtlasCategory, string>,
  channels: NETON_CHANNEL_COLORS as Record<AtlasChannel, string>,

  // Harmonic data-only connection palette
  arcPalette: {
    europeMed: "#4DA6E8",
    coastalRegional: "#49C596",
    strategicTrunk: "#E5B869",
    criticalDisruption: "#E06C5E",
    demandFunding: "#9A7FD1",
  },

  roi: {
    activeChip: {
      pixelSize: 5.2,
      outlineColor: "#FFFFFF",
      outlineWidth: 0.0,
    },
    atlas: {
      sizeImp5: 4.0,
      sizeImp4: 3.3,
      sizeDefault: 2.8,
      alpha: 0.9,
      outlineColor: "#050709",
      outlineWidth: 0.0,
    },
    selected: {
      minPixelSize: 6.2,
      outlineColor: "#FFFFFF",
      outlineWidth: 1.4,
    },
    alerted: {
      pixelSize: 5.6,
      outlineColor: "#E06C5E",
      outlineWidth: 1.0,
    },
    dimmedAlpha: 0.18,
    shockSeedColor: "#E06C5E",
    shockHighColor: "#E06C5E",
    shockMedColor: "#E5B869",
    bboxSelectedColor: "#FFFFFF",
    bboxHoverColor: "#D4D7DC",
    bboxSelectedWidth: 1.2,
    bboxHoverWidth: 0.9,
  },

  labels: {
    // ZERO permanent labels on the globe (hover/selection tooltips render in HTML overlay only)
    showPermanentLabels: false,
    fontSelected: "500 11px 'Inter', ui-sans-serif, sans-serif",
    fontActive: "500 11px 'Inter', ui-sans-serif, sans-serif",
    fontAtlas: "400 11px 'Inter', ui-sans-serif, sans-serif",
    fillPrimary: "#F2F4F7",
    fillDefault: "#E8EAED",
    fillShock: "#E6BE7A",
    outlineColor: "#050709",
    outlineWidth: 2.4,
    pixelOffsetY: -10,
  },

  arcs: {
    trunkWidthBase: 1.2,
    trunkWidthScale: 0.3,
    trunkAlphaMin: 0.62,
    trunkAlphaMax: 0.78,
    regionalWidthBase: 0.7,
    regionalWidthScale: 0.25,
    regionalAlphaMin: 0.28,
    regionalAlphaMax: 0.44,
    dimmedMultiplier: 0.18,
    dimmedWidth: 0.6,
    upstreamColor: "#E5B869",
    downstreamColor: "#49C596",
    focusAlpha: 0.92,
    focusWidthBase: 1.5,
    focusWidthScale: 1.0,
    shockHighColor: "#E06C5E",
    shockMedColor: "#E5B869",
    shockWidthBase: 1.5,
    shockWidthScale: 1.9,
    dashLengthMaritime: 16,
    dashLengthAir: 20,
    meshColor: "#4DA6E8",
    meshAlpha: 0.2,
    meshWidth: 0.65,
  },

  orbits: {
    // Short continuous vertex-alpha fading cool silver trails (ZERO barbed-wire dashes!)
    pastMinutes: 12,
    futureMinutes: 18,
    trailWidth: 0.85,
    trailPeakAlpha: 0.34,
    allOrbitsWidth: 0.6,
    allOrbitsAlpha: 0.14,
    selectedWidthPast: 1.25,
    selectedAlphaPast: 0.72,
    selectedWidthFuture: 1.05,
    selectedAlphaFuture: 0.52,
    color: "#CFD6E0",
  },

  footprint: {
    // Real 3D projected ground square + exactly 4 pyramid edges (NO neon cones!)
    maxHighlightedVisible: 4,
    halfSizeMetersDefault: 310_000,
    fillAlpha: 0.16,
    outlineColor: "#FFFFFF",
    outlineAlpha: 0.75,
    outlineWidth: 1.0,
    edgeColor: "#FFFFFF",
    edgeAlpha: 0.28,
    edgeWidth: 0.75,
  },

  subsea: {
    color: "#4DA6E8",
    alpha: 0.26,
    width: 0.7,
  },

  hazards: {
    usgsMajor: "#E06C5E",
    usgsMid: "#E5B869",
    usgsMinor: "#E5B869",
    eonetVolcano: "#E06C5E",
    eonetFire: "#E5B869",
    eonetOther: "#4DA6E8",
    outlineColor: "#050709",
    majorPixelSize: 5.5,
    minorPixelSize: 3.6,
    majorFillAlpha: 0.08,
    minorFillAlpha: 0.04,
    majorOutlineAlpha: 0.5,
    minorOutlineAlpha: 0.32,
    outerRingAlpha: 0.2,
  },

  // Monochrome satellites matching the reference aesthetic
  sensors: {
    SAR_C: "#E6E9ED",
    OPTICAL_MSI: "#D8DCE2",
    THERMAL_TIRS: "#CFD4DC",
    ATMOS_TROPOMI: "#C6CCD6",
    VIIRS_THERMAL: "#DDE1E7",
  },

  measure: {
    color: "#F2F4F7",
    previewColor: "#D9A85B",
    labelBg: "#06080A",
  },

  vision: {
    masks: {
      water_navigable: { stroke: "#4DA6E8", fillAlpha: 0.05 },
      anchorage_zone: { stroke: "#49C596", fillAlpha: 0.06, dashed: true },
      berth_slot: { stroke: "#4CC38A", fillAlpha: 0.14 },
      industrial_unit: { stroke: "#E5B869", fillAlpha: 0.08 },
      flare_zone: { stroke: "#E06C5E", fillAlpha: 0.14 },
      ref_ring: { stroke: "#8E949E", fillAlpha: 0.0, dashed: true },
      expansion_buffer: { stroke: "#9A7FD1", fillAlpha: 0.06, dashed: true },
      pit_active_zone: { stroke: "#E06C5E", fillAlpha: 0.08 },
    } as Record<string, { stroke: string; fillAlpha: number; dashed?: boolean }>,
    detectors: {
      berth_occupancy: "#4CC38A",
      vessel_os_cfar: "#4DA6E8",
      thermal_flaring: "#E5B869",
      structural_mining_change: "#9A7FD1",
      tier2_embedding_drift: "#D9A85B",
    } as Record<string, string>,
  },
} as const;

export function compactRoiMapLabel(name: string): string {
  const withoutParens = name.split(" (")[0].trim();
  const short = withoutParens.split(" / ")[0].trim();
  if (short.length <= 22) return short;
  const cut = short.slice(0, 22);
  const lastSpace = cut.lastIndexOf(" ");
  return (lastSpace >= 8 ? cut.slice(0, lastSpace) : cut).trim();
}
