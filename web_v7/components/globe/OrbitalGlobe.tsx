"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type * as CesiumTypes from "cesium";
import { resolveArtifactUrl } from "@/lib/data_client";
import type {
  AssetMasksGeoJson,
  AtlasCategory,
  AtlasChannel,
  ChipManifestPayload,
  GlobalAtlasPayload,
  GlobeProjectionMode,
  GraphCausalPayload,
  HazardRoiAlert,
  HazardsPayload,
  LayerItem,
  LiveLayersPayload,
  PassesPayload,
  RoiDefinition,
  SubseaCablesPayload,
  SurpriseEventsPayload,
  TleRecord,
  VisionDetectionProperties,
  VisionDetectionsGeoJson,
} from "@/lib/types";
import type { AtlasShockResult, WhatIfResult } from "@/lib/whatif_math";
import { formatLocalSolarTime, isDaylightAt } from "@/lib/solar_math";
import { GLOBE_THEME } from "./globe_theme";
import {
  buildGreatCircleArc,
  compileSatRecs,
  computeOrbitTracks,
  computeSatelliteTelemetry,
  EDGE_CHANNEL_COLORS,
  findNearestRoi,
  formatAltKm,
  formatCoord,
  formatUtcClock,
  getRoiColorHex,
  LAYER_STYLE,
  normalizePolygonRing,
  propagateGeodetic,
  SENSOR_COLORS,
  type SatRecEntry,
} from "./orbital_math";
import { getSatelliteIconDataUrl } from "./satellite_icons";
import { useGlobalAtlasLayers } from "./useGlobalAtlasLayers";
import {
  computeBboxFlyToTarget,
  computeGibsLodAlpha,
  loadAnomalyDiffImage,
  loadTransparentChipImage,
  resolveMosaicEntries,
  type LayerPriority,
  type MosaicLayerEntry,
} from "./chip_mosaic";
import {
  buildGibsUrlTemplate,
  getRollingDates,
  probeEffectiveGibsDate,
  shiftDateDays,
  SPECTRAL_MODE_MAP,
  toUtcDateString,
  type ImagerySource,
  type UnifiedSpectralMode,
} from "./gibs_layers";

let cesiumLoadPromise: Promise<typeof CesiumTypes> | null = null;

function loadCesiumGlobal(): Promise<typeof CesiumTypes> {
  if (typeof window === "undefined") {
    return Promise.reject(new Error("Cesium requires a browser window"));
  }
  const win = window as unknown as {
    CESIUM_BASE_URL?: string;
    Cesium?: typeof CesiumTypes;
  };
  win.CESIUM_BASE_URL = "/cesium";
  if (win.Cesium) {
    return Promise.resolve(win.Cesium);
  }
  if (!document.querySelector('link[data-neton-cesium-css="1"]')) {
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = "/cesium/Widgets/widgets.css";
    link.dataset.netonCesiumCss = "1";
    document.head.appendChild(link);
  }
  if (cesiumLoadPromise) return cesiumLoadPromise;
  cesiumLoadPromise = new Promise<typeof CesiumTypes>((resolve, reject) => {
    const script = document.createElement("script");
    script.src = "/cesium/Cesium.js";
    script.async = true;
    script.onload = () => {
      if (win.Cesium) resolve(win.Cesium);
      else reject(new Error("window.Cesium missing after loading /cesium/Cesium.js"));
    };
    script.onerror = () => reject(new Error("Failed to load /cesium/Cesium.js"));
    document.head.appendChild(script);
  });
  return cesiumLoadPromise;
}

export interface OrbitalGlobeFocusTarget {
  lat: number;
  lon: number;
  bbox?: [number, number, number, number];
  altMeters?: number;
  leftInsetPx?: number;
  rightInsetPx?: number;
  nonce: number;
}

export interface OrbitalGlobeProps {
  rois: RoiDefinition[];
  tles: TleRecord[];
  passes: PassesPayload | null;
  chips: ChipManifestPayload | null;
  surprise: SurpriseEventsPayload | null;
  graph: GraphCausalPayload | null;
  layers: LiveLayersPayload | null;
  assetMasks?: AssetMasksGeoJson | null;
  visionDetections?: VisionDetectionsGeoJson | null;
  enabledLayers: Record<string, boolean>;
  imagerySource: ImagerySource;
  changeOverlay: boolean;
  spectralMode: UnifiedSpectralMode;
  layerPriority: LayerPriority;
  showAllChips?: boolean;
  hiResEnabled: boolean;
  hideMpcClouds?: boolean;
  chipOpacity: number;
  globalSwipe: boolean;
  compareSource?: ImagerySource | null;
  measureMode?: boolean;
  onExitMeasure?: () => void;
  refreshNonce: number;
  liveMode: boolean;
  tVCutoff?: string | null;
  tKCutoff?: string | null;
  roiColorMode: "surprise" | "countdown";
  selectedRoiId: string | null;
  selectedNoradId: number | null;
  whatIfResult: WhatIfResult | null;
  simTimeIso?: string | null;
  focusTarget?: OrbitalGlobeFocusTarget | null;
  onSelectRoi: (roiId: string) => void;
  onSelectSatellite: (noradId: number) => void;
  onOpenCausalGraph?: () => void;
  onCameraChange?: (cam: { lat: number; lon: number; altMeters: number }) => void;
  onMosaicStats?: (stats: { rendered: number; total: number }) => void;
  onGibsStatus?: (status: {
    effectiveDate: string | null;
    compareDate: string | null;
    layerId: string | null;
    loading: boolean;
    staticBaseActive: boolean;
    hiResInfo: string | null;
  }) => void;
  // Global Atlas & Tactical Extensions
  atlas?: GlobalAtlasPayload | null;
  activeCategories?: AtlasCategory[] | "all";
  activeChannel?: AtlasChannel | "all";
  arcMode?: "global" | "focused";
  animateFlow?: boolean;
  showSubsea?: boolean;
  showTerminator?: boolean;
  showHazards?: boolean;
  subsea?: SubseaCablesPayload | null;
  hazards?: HazardsPayload | null;
  hazardAlerts?: HazardRoiAlert[];
  atlasShock?: AtlasShockResult | null;
  projectionMode?: GlobeProjectionMode;
  trackSatNoradId?: number | null;
}

interface ActiveLayerTooltip {
  layerId: string;
  layerLabel: string;
  color: string;
  item: LayerItem;
}

interface HoverReadout {
  kind: string;
  title: string;
  subtitle: string;
  accent: string;
}

interface SatDynamicState {
  entry: SatRecEntry;
  prevPos: CesiumTypes.Cartesian3;
  nextPos: CesiumTypes.Cartesian3;
  prevGround: CesiumTypes.Cartesian3;
  nextGround: CesiumTypes.Cartesian3;
  prevPerfMs: number;
  nextPerfMs: number;
  altMeters: number;
}

interface CameraReadout {
  lat: number;
  lon: number;
  altMeters: number;
}

const DEFAULT_CAMERA = { lon: 28, lat: 24, altMeters: 15_800_000 };
const SAT_TICK_MS = 650;
const ORBIT_REFRESH_MS = 18_000;
const SUPPORTED_LIVE_LAYERS = ["portwatch", "adsb", "asam", "firms"] as const;

function parseSimBaseMs(simTimeIso?: string | null): number {
  if (!simTimeIso) return Date.now();
  const parsed = Date.parse(simTimeIso);
  return Number.isFinite(parsed) ? parsed : Date.now();
}

function hasWebGLSupport(): boolean {
  try {
    const canvas = document.createElement("canvas");
    return Boolean(
      canvas.getContext("webgl2", { failIfMajorPerformanceCaveat: false }) ||
        canvas.getContext("webgl", { failIfMajorPerformanceCaveat: false }),
    );
  } catch {
    return false;
  }
}

function buildMarkerDataUrl(
  color: string,
  shape: "circle" | "diamond" | "triangle" | "square",
): string {
  let inner = `<circle cx="10" cy="10" r="5" fill="${color}" fill-opacity="0.92" stroke="#0B0D10" stroke-width="1.6"/>`;
  if (shape === "diamond") {
    inner = `<polygon points="10,3 17,10 10,17 3,10" fill="${color}" fill-opacity="0.92" stroke="#0B0D10" stroke-width="1.6"/>`;
  } else if (shape === "triangle") {
    inner = `<polygon points="10,3 17,16 3,16" fill="${color}" fill-opacity="0.92" stroke="#0B0D10" stroke-width="1.5"/>`;
  } else if (shape === "square") {
    inner = `<rect x="4.5" y="4.5" width="11" height="11" rx="1" fill="${color}" fill-opacity="0.92" stroke="#0B0D10" stroke-width="1.6"/>`;
  }
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 20 20">${inner}</svg>`;
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

function closeFlatRingDegrees(flat: number[]): number[] {
  if (flat.length < 6) return [];
  const out = flat.slice();
  if (
    Math.abs(out[0] - out[out.length - 2]) > 1e-6 ||
    Math.abs(out[1] - out[out.length - 1]) > 1e-6
  ) {
    out.push(out[0], out[1]);
  }
  return out;
}

export function OrbitalGlobe({
  rois,
  tles,
  passes,
  chips,
  surprise,
  graph,
  layers,
  assetMasks = null,
  visionDetections = null,
  enabledLayers,
  imagerySource,
  changeOverlay,
  spectralMode,
  layerPriority,
  showAllChips = false,
  hiResEnabled,
  hideMpcClouds = false,
  chipOpacity,
  globalSwipe,
  compareSource = null,
  measureMode = false,
  onExitMeasure,
  refreshNonce,
  liveMode,
  tVCutoff,
  tKCutoff,
  roiColorMode,
  selectedRoiId,
  selectedNoradId,
  whatIfResult,
  simTimeIso,
  focusTarget,
  onSelectRoi,
  onSelectSatellite,
  onOpenCausalGraph,
  onCameraChange,
  onMosaicStats,
  onGibsStatus,
  atlas = null,
  activeCategories = "all",
  activeChannel = "all",
  arcMode = "global",
  animateFlow = false,
  showSubsea = false,
  showTerminator = false,
  showHazards = true,
  subsea = null,
  hazards = null,
  hazardAlerts = [],
  atlasShock = null,
  projectionMode = "3d",
  trackSatNoradId = null,
}: OrbitalGlobeProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const cesiumRef = useRef<typeof CesiumTypes | null>(null);
  const viewerRef = useRef<CesiumTypes.Viewer | null>(null);

  const esriLayerRef = useRef<CesiumTypes.ImageryLayer | null>(null);
  const labelLayerRef = useRef<CesiumTypes.ImageryLayer | null>(null);
  const terminatorLayerRef = useRef<CesiumTypes.ImageryLayer | null>(null);
  const gibsLayersRef = useRef<CesiumTypes.ImageryLayer[]>([]);
  const gibsCompareLayersRef = useRef<CesiumTypes.ImageryLayer[]>([]);
  const hiResLayersRef = useRef<CesiumTypes.ImageryLayer[]>([]);
  const compareSourceLayersRef = useRef<CesiumTypes.ImageryLayer[]>([]);
  const chipLayersRef = useRef<CesiumTypes.ImageryLayer[]>([]);
  const chipLayerMetaRef = useRef<Array<{ layer: CesiumTypes.ImageryLayer; gsdM: number; sensor: string; roiId: string }>>([]);
  const chipCompareLayersRef = useRef<CesiumTypes.ImageryLayer[]>([]);
  const lastHoverIdRef = useRef<string | null>(null);
  const [r2FadeNotice, setR2FadeNotice] = useState<string | null>(null);
  const coastDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const visionDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const visionLookupRef = useRef<Map<string, VisionDetectionProperties>>(new Map());
  const [activeVisionTooltip, setActiveVisionTooltip] = useState<VisionDetectionProperties | null>(null);
  const measureDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const measurePointsRef = useRef<CesiumTypes.Cartesian3[]>([]);
  const measureModeRef = useRef<boolean>(measureMode);
  measureModeRef.current = measureMode;
  const onExitMeasureRef = useRef(onExitMeasure);
  onExitMeasureRef.current = onExitMeasure;
  const [measureLabel, setMeasureLabel] = useState<string | null>(null);
  const [measureHasPoints, setMeasureHasPoints] = useState<boolean>(false);

  // Live tile load telemetry keyed by token so stale promises never pollute a new source
  const telemetryTokenRef = useRef<number>(0);
  const telemetryRawRef = useRef<{
    inFlight: number;
    ok: number;
    err: number;
    totalMs: number;
    samples: number;
  }>({ inFlight: 0, ok: 0, err: 0, totalMs: 0, samples: 0 });
  const telemetryFlushTimerRef = useRef<number | null>(null);
  const [tileStats, setTileStats] = useState<{
    loading: number;
    ok: number;
    err: number;
    avgMs: number;
  }>({ loading: 0, ok: 0, err: 0, avgMs: 0 });
  const [cursorTelemetry, setCursorTelemetry] = useState<{
    lat: number;
    lon: number;
    isDay: boolean;
    solarTime: string;
    nearestName: string | null;
    nearestKm: number | null;
  } | null>(null);
  const atlasRef = useRef<GlobalAtlasPayload | null>(atlas);
  atlasRef.current = atlas;
  const trackSatRef = useRef<number | null>(trackSatNoradId);
  trackSatRef.current = trackSatNoradId;
  const hazardsRef = useRef<HazardsPayload | null>(hazards);
  hazardsRef.current = hazards;

  const resetTelemetry = () => {
    telemetryTokenRef.current += 1;
    telemetryRawRef.current = { inFlight: 0, ok: 0, err: 0, totalMs: 0, samples: 0 };
    if (telemetryFlushTimerRef.current !== null) {
      window.clearTimeout(telemetryFlushTimerRef.current);
      telemetryFlushTimerRef.current = null;
    }
    setTileStats({ loading: 0, ok: 0, err: 0, avgMs: 0 });
  };

  const scheduleTelemetryFlush = () => {
    if (telemetryFlushTimerRef.current !== null) return;
    telemetryFlushTimerRef.current = window.setTimeout(() => {
      telemetryFlushTimerRef.current = null;
      const r = telemetryRawRef.current;
      setTileStats({
        loading: r.inFlight,
        ok: r.ok,
        err: r.err,
        avgMs: r.samples > 0 ? Math.round(r.totalMs / r.samples) : 0,
      });
    }, 150);
  };

  const instrumentProvider = (provider: CesiumTypes.UrlTemplateImageryProvider) => {
    const token = telemetryTokenRef.current;
    const orig = provider.requestImage.bind(provider);
    provider.requestImage = (x: number, y: number, level: number, request?: CesiumTypes.Request) => {
      const res = orig(x, y, level, request);
      if (!res || typeof (res as Promise<unknown>).then !== "function") {
        return res;
      }
      const t0 = performance.now();
      if (telemetryTokenRef.current === token) {
        telemetryRawRef.current.inFlight += 1;
        scheduleTelemetryFlush();
      }
      return (res as Promise<CesiumTypes.ImageryTypes>).then(
        (img) => {
          if (telemetryTokenRef.current === token) {
            const r = telemetryRawRef.current;
            r.inFlight = Math.max(0, r.inFlight - 1);
            if (img) {
              r.ok += 1;
              r.totalMs += performance.now() - t0;
              r.samples += 1;
            }
            scheduleTelemetryFlush();
          }
          return img;
        },
        (err) => {
          if (telemetryTokenRef.current === token) {
            const r = telemetryRawRef.current;
            r.inFlight = Math.max(0, r.inFlight - 1);
            r.err += 1;
            scheduleTelemetryFlush();
          }
          throw err;
        },
      );
    };
    return provider;
  };

  const [compareSwipeLabel, setCompareSwipeLabel] = useState<{ left: string; right: string } | null>(null);
  const chipOpacityRef = useRef<number>(chipOpacity);
  chipOpacityRef.current = chipOpacity;
  const [globalSplitPct, setGlobalSplitPct] = useState(50);
  const globalSplitPctRef = useRef(50);
  globalSplitPctRef.current = globalSplitPct;
  const [gibsSwipeDates, setGibsSwipeDates] = useState<{ left: string; right: string } | null>(null);
  const [gibsEffectiveDate, setGibsEffectiveDate] = useState<string | null>(null);
  const [gibsCompareDate, setGibsCompareDate] = useState<string | null>(null);
  const [gibsLoading, setGibsLoading] = useState<boolean>(false);
  const [hiResInfo, setHiResInfo] = useState<string | null>(null);
  const [hiResDateLabel, setHiResDateLabel] = useState<string | null>(null);
  const [hiResHighCloud, setHiResHighCloud] = useState<boolean>(false);
  const [hiResInRange, setHiResInRange] = useState<boolean>(false);
  const [hiResViewportCell, setHiResViewportCell] = useState<{ lat: number; lon: number }>({
    lat: DEFAULT_CAMERA.lat,
    lon: DEFAULT_CAMERA.lon,
  });
  const lastHiResKeyRef = useRef<string>("");
  const hiResReqIdRef = useRef<number>(0);
  const hiResAbortRef = useRef<AbortController | null>(null);
  const onCameraChangeRef = useRef(onCameraChange);
  onCameraChangeRef.current = onCameraChange;

  const satDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const orbitDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const roiDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const whatIfDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const arcDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);
  const layerDsRef = useRef<CesiumTypes.CustomDataSource | null>(null);

  const satStatesRef = useRef<Map<number, SatDynamicState>>(new Map());
  const layerItemsLookupRef = useRef<Map<string, ActiveLayerTooltip>>(new Map());
  const hoverLookupRef = useRef<Map<string, HoverReadout>>(new Map());
  const markerCacheRef = useRef<Map<string, string>>(new Map());
  const lastOrbitRefreshRef = useRef<{ simMs: number; perfMs: number }>({ simMs: 0, perfMs: 0 });
  const lastFocusNonceRef = useRef<number | null>(null);
  const simClockAnchorRef = useRef<{ simMs: number; perfMs: number; frozen: boolean }>({
    simMs: parseSimBaseMs(simTimeIso),
    perfMs: 0,
    frozen: Boolean(simTimeIso),
  });

  const onSelectRoiRef = useRef(onSelectRoi);
  const onSelectSatRef = useRef(onSelectSatellite);
  const onMosaicStatsRef = useRef(onMosaicStats);
  const onGibsStatusRef = useRef(onGibsStatus);
  onSelectRoiRef.current = onSelectRoi;
  onSelectSatRef.current = onSelectSatellite;
  onMosaicStatsRef.current = onMosaicStats;
  onGibsStatusRef.current = onGibsStatus;

  const [viewerReadyTick, setViewerReadyTick] = useState(0);
  const [webglError, setWebglError] = useState<string | null>(null);
  const [hudClockMs, setHudClockMs] = useState<number>(() => parseSimBaseMs(simTimeIso));
  const [cameraReadout, setCameraReadout] = useState<CameraReadout>(DEFAULT_CAMERA);
  const [hoverReadout, setHoverReadout] = useState<HoverReadout | null>(null);
  const [hoveredRoiId, setHoveredRoiId] = useState<string | null>(null);
  const [activeLayerTooltip, setActiveLayerTooltip] = useState<ActiveLayerTooltip | null>(null);

  const compiledSats = useMemo(() => compileSatRecs(tles), [tles]);
  const compiledSatsRef = useRef<SatRecEntry[]>(compiledSats);
  compiledSatsRef.current = compiledSats;

  const selectedNoradRef = useRef<number | null>(selectedNoradId);
  selectedNoradRef.current = selectedNoradId;

  const enabledLayersRef = useRef(enabledLayers);
  enabledLayersRef.current = enabledLayers;

  const modeSpec = SPECTRAL_MODE_MAP[spectralMode];
  const isFixedMpc =
    imagerySource === "s2" || imagerySource === "s1" || imagerySource === "landsat";
  const effectiveChipMode =
    imagerySource === "esri"
      ? changeOverlay
        ? "diff"
        : null
      : imagerySource === "r2"
        ? modeSpec.chipMode ?? "auto"
        : imagerySource === "auto"
          ? modeSpec.chipMode
          : null;
  const zoomedInClose = cameraReadout.altMeters < 400_000;
  const gibsLodAlpha =
    imagerySource === "gibs"
      ? GLOBE_THEME.basemap.gibs.maxAlpha
      : imagerySource === "auto"
        ? Math.min(GLOBE_THEME.basemap.gibs.maxAlpha, computeGibsLodAlpha(cameraReadout.altMeters))
        : 0.0;
  const staticBaseActive =
    imagerySource === "esri" ||
    (imagerySource === "auto" && Boolean(modeSpec.gibs) && gibsLodAlpha < 0.15);

  const gibsLodAlphaRef = useRef<number>(gibsLodAlpha);
  gibsLodAlphaRef.current = gibsLodAlpha;

  const allMosaicEntries = useMemo(() => {
    if (!effectiveChipMode) return [];
    return resolveMosaicEntries(chips, effectiveChipMode, {
      liveMode,
      tVCutoff,
      tKCutoff,
      priority: imagerySource === "r2" || imagerySource === "esri" ? "detail" : layerPriority,
      gibsEffectiveDate: imagerySource === "r2" || imagerySource === "esri" ? null : gibsEffectiveDate,
      cameraAltMeters: zoomedInClose || imagerySource === "r2" || imagerySource === "esri" ? 200_000 : 1_000_000,
    });
  }, [chips, effectiveChipMode, liveMode, tVCutoff, tKCutoff, layerPriority, gibsEffectiveDate, zoomedInClose, imagerySource]);

  // Seamless default: render R2 raster chip only for the selected ROI unless `All chips` is enabled,
  // `Source = R2` is explicitly pinned, or Esri `Change overlay` is active.
  const mosaicEntries = useMemo(() => {
    if (imagerySource === "r2" || (imagerySource === "esri" && changeOverlay)) {
      return allMosaicEntries;
    }
    if (showAllChips) return allMosaicEntries;
    if (!selectedRoiId) return [];
    return allMosaicEntries.filter((e) => e.roiId === selectedRoiId);
  }, [allMosaicEntries, showAllChips, selectedRoiId, imagerySource, changeOverlay]);

  const topMosaicByRoi = useMemo(() => {
    const map = new Map<string, MosaicLayerEntry>();
    for (const entry of allMosaicEntries) {
      map.set(entry.roiId, entry); // later entries are drawn on top
    }
    return map;
  }, [allMosaicEntries]);

  const gsdByChipId = useMemo(() => {
    const map = new Map<string, number>();
    if (!chips) return map;
    for (const chip of Object.values(chips.chips_by_id || {})) {
      if (Number.isFinite(chip.gsd_m) && chip.gsd_m > 0) {
        map.set(chip.chip_id, chip.gsd_m);
      }
    }
    for (const pairs of Object.values(chips.pairs_by_roi || {})) {
      for (const pair of pairs) {
        if (Number.isFinite(pair.latest_chip.gsd_m) && pair.latest_chip.gsd_m > 0) {
          map.set(pair.latest_chip.chip_id, pair.latest_chip.gsd_m);
        }
        if (Number.isFinite(pair.previous_chip.gsd_m) && pair.previous_chip.gsd_m > 0) {
          map.set(pair.previous_chip.chip_id, pair.previous_chip.gsd_m);
        }
      }
    }
    return map;
  }, [chips]);

  const lookupChipGsd = useCallback(
    (entry: MosaicLayerEntry): number => {
      // MosaicLayerEntry.id is `chip:<chipId>:<band>` or `diff:<roiId>:<sensor>:<chipId>`
      const parts = entry.id.split(":");
      const chipId = parts[0] === "chip" ? parts[1] : parts[3];
      if (chipId && gsdByChipId.has(chipId)) return gsdByChipId.get(chipId)!;
      // Fallback: match by roiId + sensor
      const pairs = chips?.pairs_by_roi?.[entry.roiId];
      const match = pairs?.find((p) => p.sensor === entry.sensor);
      if (match && Number.isFinite(match.latest_chip.gsd_m) && match.latest_chip.gsd_m > 0) {
        return match.latest_chip.gsd_m;
      }
      return 0;
    },
    [chips, gsdByChipId],
  );

  useEffect(() => {
    onGibsStatusRef.current?.({
      effectiveDate: gibsEffectiveDate,
      compareDate: gibsCompareDate,
      layerId: modeSpec.gibs?.layerId ?? null,
      loading: gibsLoading,
      staticBaseActive,
      hiResInfo,
    });
  }, [gibsEffectiveDate, gibsCompareDate, modeSpec.gibs, gibsLoading, staticBaseActive, hiResInfo]);

  const getMarkerIcon = (color: string, shape: "circle" | "diamond" | "triangle" | "square") => {
    const key = `${shape}:${color}`;
    const existing = markerCacheRef.current.get(key);
    if (existing) return existing;
    const url = buildMarkerDataUrl(color, shape);
    markerCacheRef.current.set(key, url);
    return url;
  };

  useEffect(() => {
    const frozen = Boolean(simTimeIso);
    const simMs = parseSimBaseMs(simTimeIso);
    simClockAnchorRef.current = {
      simMs,
      perfMs: typeof performance !== "undefined" ? performance.now() : 0,
      frozen,
    };
    setHudClockMs(simMs);

    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (Cesium && viewer && !viewer.isDestroyed()) {
      viewer.clock.currentTime = Cesium.JulianDate.fromDate(new Date(simMs));
    }
    lastOrbitRefreshRef.current = { simMs: 0, perfMs: 0 };
  }, [simTimeIso]);

  useEffect(() => {
    const id = window.setInterval(() => {
      const anchor = simClockAnchorRef.current;
      const nowSimMs = anchor.frozen
        ? anchor.simMs
        : anchor.simMs + (performance.now() - anchor.perfMs);
      setHudClockMs(nowSimMs);
    }, 1000);
    return () => window.clearInterval(id);
  }, []);

  // Initialize Cesium Viewer once with Esri World Imagery + subtle reference labels
  useEffect(() => {
    let disposed = false;
    let handler: CesiumTypes.ScreenSpaceEventHandler | null = null;
    let viewer: CesiumTypes.Viewer | null = null;
    let removeCameraListener: (() => void) | null = null;
    let lastCamHudMs = 0;
    const satStates = satStatesRef.current;

    async function init() {
      const container = containerRef.current;
      if (!container) return;

      if (!hasWebGLSupport()) {
        if (!disposed) {
          setWebglError(
            "WebGL context unavailable in this environment. Orbital telemetry remains active.",
          );
        }
        return;
      }

      (window as unknown as { CESIUM_BASE_URL?: string }).CESIUM_BASE_URL = "/cesium";

      try {
        const Cesium = await loadCesiumGlobal();
        if (disposed || !containerRef.current) return;

        Cesium.Ion.defaultAccessToken = "";

        const esriProvider = new Cesium.UrlTemplateImageryProvider({
          url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
          maximumLevel: 18,
          credit: "Esri, Maxar, Earthstar Geographics, GIS User Community",
        });
        esriProvider.errorEvent.addEventListener((err) => {
          err.retry = false;
        });
        const satelliteImagery = new Cesium.ImageryLayer(esriProvider, {
          brightness: GLOBE_THEME.basemap.esri.brightness,
          contrast: GLOBE_THEME.basemap.esri.contrast,
          saturation: GLOBE_THEME.basemap.esri.saturation,
        });
        esriLayerRef.current = satelliteImagery;

        viewer = new Cesium.Viewer(containerRef.current, {
          baseLayer: satelliteImagery,
          baseLayerPicker: false,
          geocoder: false,
          homeButton: false,
          sceneModePicker: false,
          navigationHelpButton: false,
          animation: false,
          timeline: false,
          fullscreenButton: false,
          infoBox: false,
          selectionIndicator: false,
          skyBox: false,
          shouldAnimate: false,
          requestRenderMode: true,
          maximumRenderTimeChange: Number.POSITIVE_INFINITY,
          contextOptions: {
            webgl: {
              antialias: true,
              alpha: false,
              powerPreference: "high-performance",
            },
          },
        });

        // Subtle geographic boundaries & place labels always pinned ABOVE projected chips
        const labelLayer = viewer.imageryLayers.addImageryProvider(
          new Cesium.UrlTemplateImageryProvider({
            url: "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
            maximumLevel: 16,
            credit: "Esri Reference",
          }),
        );
        labelLayer.alpha = GLOBE_THEME.basemap.labels.defaultAlpha;
        labelLayerRef.current = labelLayer;

        const scene = viewer.scene;
        scene.backgroundColor = Cesium.Color.fromCssColorString(GLOBE_THEME.scene.backgroundColor);
        scene.globe.baseColor = Cesium.Color.fromCssColorString(GLOBE_THEME.scene.globeBaseColor);
        scene.globe.enableLighting = false;
        scene.globe.translucency.enabled = false;
        scene.globe.showGroundAtmosphere = true;
        scene.globe.dynamicAtmosphereLighting = false;
        scene.globe.depthTestAgainstTerrain = false;
        scene.fog.enabled = true;
        scene.fog.density = GLOBE_THEME.scene.fogDensity;
        if (scene.skyAtmosphere) {
          scene.skyAtmosphere.saturationShift = GLOBE_THEME.scene.skyAtmosphereSaturationShift;
          scene.skyAtmosphere.brightnessShift = GLOBE_THEME.scene.skyAtmosphereBrightnessShift;
        }
        // Allow very close port/refinery/facility inspection down to 500 m
        scene.screenSpaceCameraController.minimumZoomDistance = GLOBE_THEME.scene.minimumZoomDistance;
        scene.screenSpaceCameraController.maximumZoomDistance = GLOBE_THEME.scene.maximumZoomDistance;

        const initialAnchor = simClockAnchorRef.current;
        initialAnchor.perfMs = performance.now();
        viewer.clock.currentTime = Cesium.JulianDate.fromDate(new Date(initialAnchor.simMs));

        viewer.camera.setView({
          destination: Cesium.Cartesian3.fromDegrees(
            DEFAULT_CAMERA.lon,
            DEFAULT_CAMERA.lat,
            DEFAULT_CAMERA.altMeters,
          ),
        });

        const arcDs = new Cesium.CustomDataSource("neton-arcs");
        const coastDs = new Cesium.CustomDataSource("neton-coastlines");
        const visionDs = new Cesium.CustomDataSource("neton-vision");
        const roiDs = new Cesium.CustomDataSource("neton-rois");
        const whatIfDs = new Cesium.CustomDataSource("neton-whatif");
        const layerDs = new Cesium.CustomDataSource("neton-live-layers");
        const orbitDs = new Cesium.CustomDataSource("neton-orbits");
        const satDs = new Cesium.CustomDataSource("neton-satellites");
        const measureDs = new Cesium.CustomDataSource("neton-measure");

        coastDs.show = false;
        await viewer.dataSources.add(coastDs);
        await viewer.dataSources.add(arcDs);
        await viewer.dataSources.add(visionDs);
        await viewer.dataSources.add(roiDs);
        await viewer.dataSources.add(whatIfDs);
        await viewer.dataSources.add(layerDs);
        await viewer.dataSources.add(orbitDs);
        await viewer.dataSources.add(satDs);
        await viewer.dataSources.add(measureDs);

        // Load lightweight offline public-domain Natural Earth 110m coastlines (zero external fetch)
        fetch("/ne_110m_coastline.geojson")
          .then((r) => (r.ok ? r.json() : null))
          .then((geojson: { features?: Array<{ geometry?: { type?: string; coordinates?: unknown } }> } | null) => {
            if (disposed || !geojson?.features || !viewer || viewer.isDestroyed()) return;
            const coastColor = Cesium.Color.fromCssColorString(GLOBE_THEME.basemap.coastlines.color);
            coastDs.entities.suspendEvents();
            try {
              const addLine = (coords: unknown, idx: string) => {
                if (!Array.isArray(coords) || coords.length < 2) return;
                const flat: number[] = [];
                for (const pt of coords) {
                  if (Array.isArray(pt) && pt.length >= 2 && Number.isFinite(pt[0]) && Number.isFinite(pt[1])) {
                    flat.push(pt[0], pt[1]);
                  }
                }
                if (flat.length >= 4) {
                  coastDs.entities.add({
                    id: `coast:${idx}`,
                    polyline: {
                      positions: Cesium.Cartesian3.fromDegreesArray(flat),
                      width: GLOBE_THEME.basemap.coastlines.width,
                      material: coastColor,
                      clampToGround: true,
                    },
                  });
                }
              };
              geojson.features.forEach((f, fi) => {
                const g = f.geometry;
                if (!g) return;
                if (g.type === "LineString") addLine(g.coordinates, `${fi}`);
                else if (g.type === "MultiLineString" && Array.isArray(g.coordinates)) {
                  g.coordinates.forEach((seg, si) => addLine(seg, `${fi}_${si}`));
                }
              });
            } finally {
              coastDs.entities.resumeEvents();
            }
            viewer.scene.requestRender();
          })
          .catch(() => {
            // Non-fatal fallback keeps matte #0b0e12 background
          });

        if (disposed || viewer.isDestroyed()) {
          if (!viewer.isDestroyed()) viewer.destroy();
          return;
        }

        cesiumRef.current = Cesium;
        viewerRef.current = viewer;
        coastDsRef.current = coastDs;
        visionDsRef.current = visionDs;
        measureDsRef.current = measureDs;
        arcDsRef.current = arcDs;
        roiDsRef.current = roiDs;
        whatIfDsRef.current = whatIfDs;
        layerDsRef.current = layerDs;
        orbitDsRef.current = orbitDs;
        satDsRef.current = satDs;

        let moveEndTimer: number | null = null;
        const onCameraChanged = () => {
          const now = performance.now();
          if (now - lastCamHudMs < 200 || !viewer || viewer.isDestroyed()) return;
          lastCamHudMs = now;
          const carto = viewer.camera.positionCartographic;
          if (!carto) return;
          const lat = Cesium.Math.toDegrees(carto.latitude);
          const lon = Cesium.Math.toDegrees(carto.longitude);
          const altMeters = carto.height;
          setCameraReadout({ lat, lon, altMeters });
          onCameraChangeRef.current?.({ lat, lon, altMeters });
        };
        const onCameraMoveEnd = () => {
          if (!viewer || viewer.isDestroyed()) return;
          const carto = viewer.camera.positionCartographic;
          if (carto) {
            const lat = Cesium.Math.toDegrees(carto.latitude);
            const lon = Cesium.Math.toDegrees(carto.longitude);
            const altMeters = carto.height;
            setCameraReadout({ lat, lon, altMeters });
            onCameraChangeRef.current?.({ lat, lon, altMeters });
          }
          if (moveEndTimer !== null) window.clearTimeout(moveEndTimer);
          moveEndTimer = window.setTimeout(() => {
            if (!viewer || viewer.isDestroyed()) return;
            const c = viewer.camera.positionCartographic;
            if (!c) return;
            const lat = Cesium.Math.toDegrees(c.latitude);
            const lon = Cesium.Math.toDegrees(c.longitude);
            const altMeters = c.height;
            setHiResViewportCell({
              lat: Math.round(lat * 2) / 2,
              lon: Math.round(lon * 2) / 2,
            });
            setHiResInRange((prev) => (prev ? altMeters <= 260_000 : altMeters < 180_000));
          }, 500);
        };
        const cancelActiveFlight = () => {
          if (viewer && !viewer.isDestroyed()) {
            viewer.camera.cancelFlight();
          }
        };
        const onCanvasPointerLeave = () => {
          lastHoverIdRef.current = null;
          setHoverReadout(null);
          setHoveredRoiId(null);
          setCursorTelemetry(null);
        };
        const canvasEl = scene.canvas;
        canvasEl.addEventListener("wheel", cancelActiveFlight, { passive: true });
        canvasEl.addEventListener("pointerdown", cancelActiveFlight, { passive: true });
        canvasEl.addEventListener("pointerleave", onCanvasPointerLeave, { passive: true });

        viewer.camera.percentageChanged = 0.01;
        viewer.camera.changed.addEventListener(onCameraChanged);
        viewer.camera.moveEnd.addEventListener(onCameraMoveEnd);
        removeCameraListener = () => {
          if (moveEndTimer !== null) window.clearTimeout(moveEndTimer);
          canvasEl.removeEventListener("wheel", cancelActiveFlight);
          canvasEl.removeEventListener("pointerdown", cancelActiveFlight);
          canvasEl.removeEventListener("pointerleave", onCanvasPointerLeave);
          if (viewer && !viewer.isDestroyed()) {
            viewer.camera.changed.removeEventListener(onCameraChanged);
            viewer.camera.moveEnd.removeEventListener(onCameraMoveEnd);
          }
        };

        handler = new Cesium.ScreenSpaceEventHandler(scene.canvas);

        const resolveEntityId = (position: CesiumTypes.Cartesian2): string | null => {
          if (!viewer || viewer.isDestroyed()) return null;
          const picked = viewer.scene.pick(position);
          if (!picked || !picked.id) return null;
          if (typeof picked.id === "string") return picked.id;
          const id = picked.id instanceof Cesium.Entity ? picked.id.id : null;
          return typeof id === "string" ? id : null;
        };

        const extractRoiId = (id: string): string | null => {
          if (
            id.startsWith("roi:") ||
            id.startsWith("roi_hit:") ||
            id.startsWith("roi_ring:") ||
            id.startsWith("roi_bbox:") ||
            id.startsWith("whatif:")
          ) {
            const colon = id.indexOf(":");
            return id.slice(colon + 1) || null;
          }
          return null;
        };

        handler.setInputAction((movement: CesiumTypes.ScreenSpaceEventHandler.PositionedEvent) => {
          if (measureModeRef.current && measureDsRef.current && viewer && !viewer.isDestroyed()) {
            const pt = viewer.camera.pickEllipsoid(movement.position, viewer.scene.globe.ellipsoid);
            if (!pt) return;
            const pts = measurePointsRef.current;
            const mds = measureDsRef.current;
            if (pts.length >= 2) {
              mds.entities.removeAll();
              pts.length = 0;
              setMeasureLabel(null);
            }
            pts.push(pt);
            setMeasureHasPoints(true);
            mds.entities.add({
              id: `measure_pt:${pts.length}`,
              position: pt,
              point: {
                pixelSize: 6,
                color: Cesium.Color.fromCssColorString(GLOBE_THEME.measure.color),
                outlineColor: Cesium.Color.fromCssColorString(GLOBE_THEME.scene.backgroundColor),
                outlineWidth: 1.5,
              },
            });
            if (pts.length === 2) {
              const ca = Cesium.Cartographic.fromCartesian(pts[0]);
              const cb = Cesium.Cartographic.fromCartesian(pts[1]);
              const geo = new Cesium.EllipsoidGeodesic(ca, cb);
              const meters = geo.surfaceDistance;
              const text = meters >= 1000 ? `${(meters / 1000).toFixed(2)} km` : `${Math.round(meters)} m`;
              setMeasureLabel(text);
              const mid = Cesium.Cartesian3.midpoint(pts[0], pts[1], new Cesium.Cartesian3());
              mds.entities.add({
                id: "measure_line",
                polyline: {
                  positions: [pts[0], pts[1]],
                  width: 1.6,
                  material: Cesium.Color.fromCssColorString(GLOBE_THEME.measure.color).withAlpha(0.92),
                  clampToGround: true,
                },
              });
              mds.entities.add({
                id: "measure_label",
                position: mid,
                label: {
                  text,
                  font: "600 11px 'IBM Plex Mono', monospace",
                  fillColor: Cesium.Color.fromCssColorString(GLOBE_THEME.measure.color),
                  backgroundColor: Cesium.Color.fromCssColorString(GLOBE_THEME.measure.labelBg).withAlpha(0.95),
                  showBackground: true,
                  backgroundPadding: new Cesium.Cartesian2(6, 3),
                  pixelOffset: new Cesium.Cartesian2(0, -10),
                  disableDepthTestDistance: 0,
                },
              });
            }
            viewer.scene.requestRender();
            return;
          }

          const id = resolveEntityId(movement.position);
          if (!id) {
            setActiveLayerTooltip(null);
            return;
          }
          if (id.startsWith("sat:") || id.startsWith("sat_swath:")) {
            const norad = Number.parseInt(id.slice(id.indexOf(":") + 1), 10);
            if (Number.isFinite(norad)) {
              setActiveLayerTooltip(null);
              onSelectSatRef.current(norad);
            }
            return;
          }
          const roiId = extractRoiId(id);
          if (roiId) {
            setActiveLayerTooltip(null);
            onSelectRoiRef.current(roiId);
            return;
          }
          if (id.startsWith("hazard:")) {
            const evId = id.slice(7);
            const ev = hazardsRef.current?.events.find((x) => x.event_id === evId);
            if (ev) {
              setActiveVisionTooltip(null);
              setActiveLayerTooltip({
                layerId: ev.source,
                layerLabel: ev.source === "usgs" ? "USGS Earthquake" : `NASA EONET (${ev.kind})`,
                color:
                  ev.source === "usgs"
                    ? GLOBE_THEME.hazards.usgsMajor
                    : GLOBE_THEME.hazards.eonetFire,
                item: {
                  item_id: ev.event_id,
                  lat: ev.lat,
                  lon: ev.lon,
                  label: ev.title,
                  severity: ev.magnitude !== null ? Math.min(1, ev.magnitude / 8) : 0.6,
                  timestamp_utc: ev.time_utc,
                  meta: {
                    magnitude: ev.magnitude,
                    depth_km: ev.depth_km,
                    kind: ev.kind,
                  },
                },
              });
            }
            return;
          }
          if (id.startsWith("vision:")) {
            const detProps = visionLookupRef.current.get(id) ?? null;
            setActiveLayerTooltip(null);
            setActiveVisionTooltip(detProps);
            return;
          }
          if (id.startsWith("layer:")) {
            const info = layerItemsLookupRef.current.get(id);
            setActiveVisionTooltip(null);
            setActiveLayerTooltip(info ?? null);
            return;
          }
          setActiveVisionTooltip(null);
          setActiveLayerTooltip(null);
        }, Cesium.ScreenSpaceEventType.LEFT_CLICK);

        let lastHoverMs = 0;
        handler.setInputAction((movement: CesiumTypes.ScreenSpaceEventHandler.MotionEvent) => {
          const now = performance.now();
          if (now - lastHoverMs < 65 || !viewer || viewer.isDestroyed()) return;
          lastHoverMs = now;

          // Update live cursor telemetry (lat/lon, local solar DAY/NIGHT, nearest Atlas ROI)
          const cart = viewer.camera.pickEllipsoid(movement.endPosition, viewer.scene.globe.ellipsoid);
          if (cart) {
            const cg = Cesium.Cartographic.fromCartesian(cart);
            const lat = Cesium.Math.toDegrees(cg.latitude);
            const lon = Cesium.Math.toDegrees(cg.longitude);
            const refDate = new Date(simClockAnchorRef.current.simMs);
            const near = atlasRef.current ? findNearestRoi(lat, lon, atlasRef.current.rois) : null;
            setCursorTelemetry({
              lat,
              lon,
              isDay: isDaylightAt(lat, lon, refDate),
              solarTime: formatLocalSolarTime(lon, refDate),
              nearestName: near ? near.roi.name.split(" (")[0] : null,
              nearestKm: near ? Math.round(near.distanceKm) : null,
            });
          } else {
            setCursorTelemetry(null);
          }

          const id = resolveEntityId(movement.endPosition);
          if (id === lastHoverIdRef.current) return;
          lastHoverIdRef.current = id;

          const canvas = viewer.scene.canvas;
          if (measureModeRef.current) {
            canvas.style.cursor = "crosshair";
            const pts = measurePointsRef.current;
            if (pts.length === 1 && measureDsRef.current) {
              const cur = viewer.camera.pickEllipsoid(movement.endPosition, viewer.scene.globe.ellipsoid);
              if (cur) {
                const mds = measureDsRef.current;
                const old = mds.entities.getById("measure_preview");
                if (old) mds.entities.remove(old);
                mds.entities.add({
                  id: "measure_preview",
                  polyline: {
                    positions: [pts[0], cur],
                    width: 1.2,
                    material: new Cesium.PolylineDashMaterialProperty({
                      color: Cesium.Color.fromCssColorString(GLOBE_THEME.measure.previewColor),
                      dashLength: 8,
                    }),
                    clampToGround: true,
                  },
                });
                const ca = Cesium.Cartographic.fromCartesian(pts[0]);
                const cb = Cesium.Cartographic.fromCartesian(cur);
                const meters = new Cesium.EllipsoidGeodesic(ca, cb).surfaceDistance;
                setMeasureLabel(meters >= 1000 ? `${(meters / 1000).toFixed(2)} km` : `${Math.round(meters)} m`);
                viewer.scene.requestRender();
              }
            }
            return;
          }
          if (!id) {
            canvas.style.cursor = "grab";
            setHoverReadout(null);
            setHoveredRoiId(null);
            return;
          }

          const roiId = extractRoiId(id);
          const lookupKey = roiId
            ? `roi:${roiId}`
            : id.startsWith("sat_swath:")
              ? `sat:${id.slice(10)}`
              : id;
          setHoveredRoiId(roiId);

          const info = hoverLookupRef.current.get(lookupKey) ?? null;
          if (info) {
            canvas.style.cursor = "pointer";
            setHoverReadout(info);
          } else if (roiId && atlasRef.current) {
            const ar = atlasRef.current.rois.find((x) => x.roi_id === roiId);
            if (ar) {
              canvas.style.cursor = "pointer";
              setHoverReadout({
                kind: `${ar.category.replace(/_/g, " ")} · ${ar.monitoring_tier === "ACTIVE_CHIP" ? "ACTIVE" : "ATLAS"}`,
                title: ar.name,
                subtitle: `${ar.country_iso} · ${ar.h3_r7}${ar.linked_tickers.length ? ` · ${ar.linked_tickers.slice(0, 2).join("/")}` : ""}`,
                accent: GLOBE_THEME.categories[ar.category] ?? "#6E9EC4",
              });
            } else {
              canvas.style.cursor = "grab";
              setHoverReadout(null);
            }
          } else {
            canvas.style.cursor = "grab";
            setHoverReadout(null);
          }
        }, Cesium.ScreenSpaceEventType.MOUSE_MOVE);

        setViewerReadyTick((v) => v + 1);
      } catch (err) {
        if (!disposed) {
          const message = err instanceof Error ? err.message : String(err);
          setWebglError(`CesiumJS WebGL initialization failed: ${message}`);
        }
      }
    }

    void init();

    return () => {
      disposed = true;
      if (removeCameraListener) removeCameraListener();
      if (handler && !handler.isDestroyed()) handler.destroy();
      if (viewer && !viewer.isDestroyed()) viewer.destroy();
      viewerRef.current = null;
      cesiumRef.current = null;
      esriLayerRef.current = null;
      labelLayerRef.current = null;
      gibsLayersRef.current = [];
      gibsCompareLayersRef.current = [];
      hiResLayersRef.current = [];
      compareSourceLayersRef.current = [];
      chipLayersRef.current = [];
      chipLayerMetaRef.current = [];
      chipCompareLayersRef.current = [];
      coastDsRef.current = null;
      visionDsRef.current = null;
      measureDsRef.current = null;
      satDsRef.current = null;
      orbitDsRef.current = null;
      roiDsRef.current = null;
      whatIfDsRef.current = null;
      arcDsRef.current = null;
      layerDsRef.current = null;
      satStates.clear();
    };
  }, []);

  // Level 1: Global rolling NASA GIBS WMTS mosaic (T_v-2d -> T_v-1d -> T_v) + optional swipe (T_v-7d)
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed()) return;

    let cancelled = false;
    const gibsSpec = modeSpec.gibs;
    const showGlobal =
      Boolean(gibsSpec) &&
      (imagerySource === "gibs" || (imagerySource === "auto" && enabledLayers.gibs !== false));

    const clearGibsLayers = () => {
      for (const layer of gibsLayersRef.current) {
        if (viewer.imageryLayers.contains(layer)) {
          viewer.imageryLayers.remove(layer, true);
        }
      }
      for (const layer of gibsCompareLayersRef.current) {
        if (viewer.imageryLayers.contains(layer)) {
          viewer.imageryLayers.remove(layer, true);
        }
      }
      gibsLayersRef.current = [];
      gibsCompareLayersRef.current = [];
    };

    const enforceZOrder = () => {
      // Always keep MPC layers above GIBS, R2 ROI chips strictly ABOVE MPC, and labels strictly on top.
      for (const layer of hiResLayersRef.current) {
        if (viewer.imageryLayers.contains(layer)) {
          viewer.imageryLayers.raiseToTop(layer);
        }
      }
      for (const layer of chipLayersRef.current) {
        if (viewer.imageryLayers.contains(layer)) {
          viewer.imageryLayers.raiseToTop(layer);
        }
      }
      if (terminatorLayerRef.current && viewer.imageryLayers.contains(terminatorLayerRef.current)) {
        viewer.imageryLayers.raiseToTop(terminatorLayerRef.current);
      }
      if (labelLayerRef.current && viewer.imageryLayers.contains(labelLayerRef.current)) {
        viewer.imageryLayers.raiseToTop(labelLayerRef.current);
      }
    };

    if (!showGlobal || !gibsSpec) {
      clearGibsLayers();
      setGibsSwipeDates(null);
      setGibsEffectiveDate(null);
      setGibsCompareDate(null);
      setGibsLoading(false);
      return;
    }

    const anchorIso = liveMode ? new Date().toISOString() : tVCutoff || new Date().toISOString();
    const rawAnchorDate = toUtcDateString(anchorIso);
    setGibsLoading(true);

    (async () => {
      const effectiveDate = await probeEffectiveGibsDate(gibsSpec, rawAnchorDate, 2);
      if (cancelled || viewer.isDestroyed()) return;

      const rollingDates = getRollingDates(effectiveDate, 3); // [T-2d, T-1d, T]
      const compareDate = globalSwipe ? shiftDateDays(effectiveDate, -7) : null;
      const compareDates = compareDate ? getRollingDates(compareDate, 3) : [];

      const makeLayer = (
        dateStr: string,
        splitDirection: CesiumTypes.SplitDirection,
      ): CesiumTypes.ImageryLayer => {
        const provider = instrumentProvider(
          new Cesium.UrlTemplateImageryProvider({
            url: buildGibsUrlTemplate(gibsSpec, dateStr),
            tilingScheme: new Cesium.WebMercatorTilingScheme(),
            minimumLevel: 1,
            maximumLevel: gibsSpec.maxLevel,
            credit: `${gibsSpec.credit} (${dateStr})`,
          }),
        );
        // Silence transient 404/503 tile errors on unpublished swath tiles
        provider.errorEvent.addEventListener((err) => {
          err.retry = false;
        });

        const effGibsAlpha = Math.min(
          GLOBE_THEME.basemap.gibs.maxAlpha,
          chipOpacityRef.current * gibsLodAlphaRef.current,
        );
        const layer = new Cesium.ImageryLayer(provider, {
          alpha: effGibsAlpha,
          brightness: GLOBE_THEME.basemap.gibs.brightness,
          contrast: GLOBE_THEME.basemap.gibs.contrast,
          saturation: GLOBE_THEME.basemap.gibs.saturation,
          colorToAlpha: gibsSpec.usesBlackAlphaMask ? Cesium.Color.BLACK : undefined,
          colorToAlphaThreshold: gibsSpec.usesBlackAlphaMask ? 0.025 : undefined,
        });
        layer.show = effGibsAlpha > 0.02;
        layer.splitDirection = splitDirection;
        return layer;
      };

      clearGibsLayers();

      const addedMain: CesiumTypes.ImageryLayer[] = [];
      const addedCompare: CesiumTypes.ImageryLayer[] = [];
      let insertIdx = 1; // strictly above index 0 (Esri World Imagery)

      if (globalSwipe && compareDates.length > 0) {
        viewer.scene.splitPosition = globalSplitPct / 100;
        for (const d of compareDates) {
          const l = makeLayer(d, Cesium.SplitDirection.LEFT);
          viewer.imageryLayers.add(l, insertIdx++);
          addedCompare.push(l);
        }
        for (const d of rollingDates) {
          const l = makeLayer(d, Cesium.SplitDirection.RIGHT);
          viewer.imageryLayers.add(l, insertIdx++);
          addedMain.push(l);
        }
        setGibsSwipeDates({ left: compareDate!, right: effectiveDate });
      } else {
        for (const d of rollingDates) {
          const l = makeLayer(d, Cesium.SplitDirection.NONE);
          viewer.imageryLayers.add(l, insertIdx++);
          addedMain.push(l);
        }
        setGibsSwipeDates(null);
      }

      gibsLayersRef.current = addedMain;
      gibsCompareLayersRef.current = addedCompare;
      enforceZOrder();
      viewer.scene.requestRender();

      setGibsEffectiveDate(effectiveDate);
      setGibsCompareDate(compareDate);
      setGibsLoading(false);
    })();

    return () => {
      cancelled = true;
    };
    // Intentionally exclude globalSplitPct so dragging swipe only updates scene.splitPosition
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [imagerySource, modeSpec.gibs, enabledLayers.gibs, liveMode, tVCutoff, globalSwipe, refreshNonce, viewerReadyTick]);

  // Update native Cesium split position instantly when dragging Global Swipe
  useEffect(() => {
    const viewer = viewerRef.current;
    if (!viewer || viewer.isDestroyed() || !globalSwipe) return;
    viewer.scene.splitPosition = globalSplitPct / 100;
  }, [globalSplitPct, globalSwipe]);

  // Level 2: Project real R2 satellite chips onto the globe in exact bbox & oldest->newest z-order
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed()) return;

    let cancelled = false;
    const showChips =
      Boolean(effectiveChipMode) &&
      (imagerySource === "r2" ||
        (imagerySource === "esri" && changeOverlay) ||
        (imagerySource === "auto" && enabledLayers.chips !== false));

    const clearChipLayers = () => {
      for (const layer of chipLayersRef.current) {
        if (viewer.imageryLayers.contains(layer)) {
          viewer.imageryLayers.remove(layer, true);
        }
      }
      for (const layer of chipCompareLayersRef.current) {
        if (viewer.imageryLayers.contains(layer)) {
          viewer.imageryLayers.remove(layer, true);
        }
      }
      chipLayersRef.current = [];
      chipLayerMetaRef.current = [];
      chipCompareLayersRef.current = [];
    };

    if (!showChips || mosaicEntries.length === 0) {
      clearChipLayers();
      onMosaicStatsRef.current?.({ rendered: 0, total: mosaicEntries.length });
      return;
    }

    (async () => {
      // Load & strip edge-connected nodata pixels (or neutral pixels for Esri Change overlay)
      const isAnomalyOnly = imagerySource === "esri" && changeOverlay;
      const isR2Swipe = imagerySource === "r2" && globalSwipe && Boolean(chips);
      const processed = await Promise.all(
        mosaicEntries.map(async (entry) => ({
          entry,
          image: isAnomalyOnly
            ? await loadAnomalyDiffImage(entry.url)
            : await loadTransparentChipImage(entry.url, entry.band),
        })),
      );
      if (cancelled || viewer.isDestroyed()) return;

      const providers: Array<{
        entry: (typeof mosaicEntries)[number];
        provider: CesiumTypes.SingleTileImageryProvider;
      }> = [];

      for (const item of processed) {
        if (!item.image) continue;
        const [west, south, east, north] = item.entry.bbox;
        if (
          !Number.isFinite(west) ||
          !Number.isFinite(south) ||
          !Number.isFinite(east) ||
          !Number.isFinite(north) ||
          east <= west ||
          north <= south
        ) {
          continue;
        }
        try {
          const rectangle = Cesium.Rectangle.fromDegrees(west, south, east, north);
          const provider = await Cesium.SingleTileImageryProvider.fromUrl(item.image.dataUrl, {
            rectangle,
            credit: `${item.entry.sensor} ${item.entry.acquiredAtUtc.slice(0, 10)}`,
          });
      providers.push({ entry: item.entry, provider });
        } catch {
          // Skip failed chip without breaking mosaic composition
        }
      }

      if (cancelled || viewer.isDestroyed()) return;

      const prevCompareProviders: CesiumTypes.SingleTileImageryProvider[] = [];
      if (isR2Swipe && chips) {
        const pairList = Object.values(chips.pairs_by_roi || {}).flat();
        const loadedPrev = await Promise.all(
          pairList.map(async (p) => {
            const bandKey =
              effectiveChipMode === "swir" && p.previous_chip.overlay_paths.swir
                ? "swir"
                : effectiveChipMode === "sar" && p.previous_chip.overlay_paths.sar_vv
                  ? "sar_vv"
                  : p.previous_chip.overlay_paths.rgb
                    ? "rgb"
                    : "swir";
            const rel = p.previous_chip.overlay_paths[bandKey];
            if (!rel || !Array.isArray(p.previous_chip.bbox) || p.previous_chip.bbox.length !== 4) return null;
            const img = await loadTransparentChipImage(
              resolveArtifactUrl(rel),
              bandKey === "sar_vv" ? "sar_vv" : bandKey === "swir" ? "swir" : "rgb",
            );
            return img ? { bbox: p.previous_chip.bbox, img } : null;
          }),
        );
        if (cancelled || viewer.isDestroyed()) return;
        for (const item of loadedPrev) {
          if (!item) continue;
          try {
            const rect = Cesium.Rectangle.fromDegrees(item.bbox[0], item.bbox[1], item.bbox[2], item.bbox[3]);
            prevCompareProviders.push(await Cesium.SingleTileImageryProvider.fromUrl(item.img.dataUrl, { rectangle: rect }));
          } catch {
            // Skip invalid previous chip
          }
        }
      }

      clearChipLayers();

      // Insert sequentially ABOVE World_Imagery (0) + GIBS Level 1 + optional MPC layers, BELOW labels
      const added: CesiumTypes.ImageryLayer[] = [];
      const addedMeta: Array<{ layer: CesiumTypes.ImageryLayer; gsdM: number; sensor: string; roiId: string }> = [];
      const addedPrev: CesiumTypes.ImageryLayer[] = [];
      let insertIndex =
        1 +
        gibsLayersRef.current.length +
        gibsCompareLayersRef.current.length +
        hiResLayersRef.current.length +
        compareSourceLayersRef.current.length;
      if (isR2Swipe) {
        viewer.scene.splitPosition = globalSplitPctRef.current / 100;
        for (const prov of prevCompareProviders) {
          const l = viewer.imageryLayers.addImageryProvider(prov, insertIndex++);
          l.alpha = chipOpacityRef.current;
          l.splitDirection = Cesium.SplitDirection.LEFT;
          addedPrev.push(l);
        }
      }
      const curAlt = viewer.camera.positionCartographic?.height ?? DEFAULT_CAMERA.altMeters;
      const curH = viewer.canvas.clientHeight || window.innerHeight || 900;
      const curMpp = (2 * Math.max(100, curAlt) * Math.tan(Math.PI / 6)) / Math.max(300, curH);
      let nextFadeNotice: string | null = null;
      for (const { entry, provider } of providers) {
        const gsdM = lookupChipGsd(entry);
        const layer = viewer.imageryLayers.addImageryProvider(provider, insertIndex);
        let initAlpha = chipOpacityRef.current;
        if (imagerySource === "auto" && gsdM > 0) {
          const fadeThreshold = gsdM / GLOBE_THEME.basemap.chipCloseRangeFade.autoFadeRatio;
          if (curMpp < fadeThreshold) {
            const ratio = Math.max(0, Math.min(1, curMpp / fadeThreshold));
            initAlpha = Math.max(
              GLOBE_THEME.basemap.chipCloseRangeFade.minFadedAlpha,
              chipOpacityRef.current * ratio,
            );
            nextFadeNotice = `R2 chip faded · ${Math.round(gsdM)}m GSD`;
          }
        }
        layer.alpha = initAlpha;
        layer.brightness = 1.0;
        layer.contrast = 1.04;
        layer.splitDirection = isR2Swipe ? Cesium.SplitDirection.RIGHT : Cesium.SplitDirection.NONE;
        added.push(layer);
        addedMeta.push({ layer, gsdM, sensor: entry.sensor, roiId: entry.roiId });
        insertIndex++;
      }

      // Always keep subtle geographic labels layer pinned on top of all imagery
      if (terminatorLayerRef.current && viewer.imageryLayers.contains(terminatorLayerRef.current)) {
        viewer.imageryLayers.raiseToTop(terminatorLayerRef.current);
      }
      if (labelLayerRef.current && viewer.imageryLayers.contains(labelLayerRef.current)) {
        viewer.imageryLayers.raiseToTop(labelLayerRef.current);
      }

      chipLayersRef.current = added;
      chipLayerMetaRef.current = addedMeta;
      chipCompareLayersRef.current = addedPrev;
      setR2FadeNotice(nextFadeNotice);
      onMosaicStatsRef.current?.({ rendered: added.length, total: mosaicEntries.length });
      viewer.scene.requestRender();
    })();

    return () => {
      cancelled = true;
    };
  }, [mosaicEntries, imagerySource, changeOverlay, globalSwipe, chips, enabledLayers.chips, effectiveChipMode, viewerReadyTick, lookupChipGsd]);

  // Render Prior-Guided Vision masks & Tier 1/2 detections (ideal above Esri static)
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    const visionDs = visionDsRef.current;
    if (!Cesium || !viewer || !visionDs || viewer.isDestroyed()) return;

    visionDs.entities.removeAll();
    visionLookupRef.current.clear();
    for (const k of Array.from(hoverLookupRef.current.keys())) {
      if (k.startsWith("vision:")) hoverLookupRef.current.delete(k);
    }

    if (enabledLayers.vision === false) {
      setActiveVisionTooltip(null);
      viewer.scene.requestRender();
      return;
    }

    const MASK_COLORS = GLOBE_THEME.vision.masks;
    const DET_COLORS = GLOBE_THEME.vision.detectors;

    const addPolyRing = (ring: unknown, style: { stroke: string; fillAlpha: number; dashed?: boolean }, id: string) => {
      if (!Array.isArray(ring) || ring.length < 3) return;
      const flat: number[] = [];
      for (const pt of ring) {
        if (Array.isArray(pt) && pt.length >= 2 && Number.isFinite(pt[0]) && Number.isFinite(pt[1])) {
          flat.push(pt[0], pt[1]);
        }
      }
      if (flat.length < 6) return;
      const color = Cesium.Color.fromCssColorString(style.stroke);
      const closed = closeFlatRingDegrees(flat);
      if (style.fillAlpha > 0) {
        visionDs.entities.add({
          id: `vmask_fill:${id}`,
          polygon: {
            hierarchy: new Cesium.PolygonHierarchy(Cesium.Cartesian3.fromDegreesArray(flat)),
            height: 8,
            material: color.withAlpha(style.fillAlpha),
            outline: false,
          },
        });
      }
      visionDs.entities.add({
        id: `vmask_edge:${id}`,
        polyline: {
          positions: Cesium.Cartesian3.fromDegreesArray(closed),
          width: 1.0,
          material: style.dashed
            ? new Cesium.PolylineDashMaterialProperty({ color: color.withAlpha(0.7), dashLength: 10 })
            : color.withAlpha(0.72),
          clampToGround: true,
        },
      });
    };

    visionDs.entities.suspendEvents();
    try {
      for (const feat of assetMasks?.features ?? []) {
        const cls = feat.properties.prior_class;
        const style = MASK_COLORS[cls] ?? { stroke: "#6C9BC2", fillAlpha: 0.04 };
        const geom = feat.geometry;
        if (!geom) continue;
        if (geom.type === "Polygon" && Array.isArray(geom.coordinates) && geom.coordinates[0]) {
          addPolyRing(geom.coordinates[0], style, feat.properties.feature_id);
        } else if (geom.type === "MultiPolygon" && Array.isArray(geom.coordinates)) {
          (geom.coordinates as unknown[][]).forEach((poly, pi) => {
            if (Array.isArray(poly) && poly[0]) {
              addPolyRing(poly[0], style, `${feat.properties.feature_id}_${pi}`);
            }
          });
        }
      }

      for (const feat of visionDetections?.features ?? []) {
        const p = feat.properties;
        const [lon, lat] = feat.geometry.coordinates;
        if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue;
        const entityId = `vision:${p.detection_id}`;
        const hex =
          p.detector_type === "vessel_os_cfar" && p.ais_status === "dark_candidate"
            ? GLOBE_THEME.roi.shockHighColor
            : p.detector_type === "vessel_os_cfar" && p.ais_status === "unmatched_no_ais_coverage"
              ? GLOBE_THEME.roi.shockMedColor
              : DET_COLORS[p.detector_type] ?? GLOBE_THEME.sensors.SAR_C;
        const shape =
          p.detector_type === "vessel_os_cfar"
            ? "diamond"
            : p.detector_type === "thermal_flaring"
              ? "triangle"
              : p.detector_type === "berth_occupancy"
                ? "square"
                : "circle";
        visionLookupRef.current.set(entityId, p);
        hoverLookupRef.current.set(entityId, {
          kind: p.detector_type.replaceAll("_", " "),
          title:
            p.ais_status === "dark_candidate"
              ? "Dark vessel candidate"
              : p.ais_status === "unmatched_no_ais_coverage"
                ? "Vessel (no AIS coverage)"
                : p.ais_status === "ais_matched"
                  ? "Vessel (AIS matched)"
                  : p.detector_type.replaceAll("_", " "),
          subtitle: `${p.sensor_source} · ${p.metric_value} ${p.metric_unit}${p.corroborated ? " · corroborated" : ""}`,
          accent: hex,
        });
        visionDs.entities.add({
          id: entityId,
          position: Cesium.Cartesian3.fromDegrees(lon, lat, 350),
          billboard: {
            image: getMarkerIcon(hex, shape),
            scale: p.corroborated ? 1.05 : 0.9,
            verticalOrigin: Cesium.VerticalOrigin.CENTER,
            horizontalOrigin: Cesium.HorizontalOrigin.CENTER,
          },
        });
      }
    } finally {
      visionDs.entities.resumeEvents();
    }
    viewer.scene.requestRender();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [assetMasks, visionDetections, enabledLayers.vision, viewerReadyTick]);

  // Reset live tile counters immediately when switching sources or modes
  useEffect(() => {
    resetTelemetry();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [imagerySource, spectralMode]);

  // Clear measurement graphics when exiting measure mode
  useEffect(() => {
    if (!measureMode && measureDsRef.current) {
      const mds = measureDsRef.current;
      const oldPreview = mds.entities.getById("measure_preview");
      if (oldPreview) mds.entities.remove(oldPreview);
    }
    if (viewerRef.current && !viewerRef.current.isDestroyed()) {
      viewerRef.current.scene.canvas.style.cursor = measureMode ? "crosshair" : "grab";
    }
  }, [measureMode]);

  // Hard-lock base visibility: when Source !== 'Auto', Esri World Imagery is strictly hidden
  // (unless explicitly selected as the main source or cross-source Swipe comparison source).
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed()) return;

    const useCompareSource =
      globalSwipe &&
      imagerySource !== "auto" &&
      imagerySource !== "gibs" &&
      imagerySource !== "r2" &&
      Boolean(compareSource && compareSource !== imagerySource);
    const esriActive =
      imagerySource === "auto" ||
      imagerySource === "esri" ||
      (useCompareSource && compareSource === "esri");
    if (esriLayerRef.current) {
      esriLayerRef.current.show = esriActive;
      if (useCompareSource && compareSource === "esri" && imagerySource !== "esri") {
        esriLayerRef.current.splitDirection = Cesium.SplitDirection.LEFT;
      } else if (useCompareSource && compareSource && imagerySource === "esri") {
        esriLayerRef.current.splitDirection = Cesium.SplitDirection.RIGHT;
      } else {
        esriLayerRef.current.splitDirection = Cesium.SplitDirection.NONE;
      }
    }
    if (coastDsRef.current) {
      coastDsRef.current.show = imagerySource !== "auto" && imagerySource !== "esri";
    }
    viewer.scene.requestRender();
  }, [imagerySource, globalSwipe, compareSource, viewerReadyTick]);

  // Cross-source left-side Swipe layer (compareSource vs fixed main source)
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed()) return;

    const clearCompare = () => {
      for (const l of compareSourceLayersRef.current) {
        if (viewer.imageryLayers.contains(l)) viewer.imageryLayers.remove(l, true);
      }
      compareSourceLayersRef.current = [];
    };

    if (
      !globalSwipe ||
      !compareSource ||
      compareSource === imagerySource ||
      imagerySource === "auto" ||
      imagerySource === "gibs" ||
      imagerySource === "r2"
    ) {
      clearCompare();
      setCompareSwipeLabel(null);
      return;
    }

    if (compareSource === "esri") {
      clearCompare();
      viewer.scene.splitPosition = globalSplitPct / 100;
      setCompareSwipeLabel({ left: "Esri static", right: imagerySource.toUpperCase() });
      viewer.scene.requestRender();
      return;
    }

    let cancelled = false;
    const controller = new AbortController();

    (async () => {
      clearCompare();
      viewer.scene.splitPosition = globalSplitPct / 100;
      const added: CesiumTypes.ImageryLayer[] = [];

      if (compareSource === "gibs") {
        const gibsSpec = SPECTRAL_MODE_MAP.rgb.gibs!;
        const d = await probeEffectiveGibsDate(
          gibsSpec,
          toUtcDateString(liveMode ? Date.now() : tVCutoff || Date.now()),
          2,
        );
        if (cancelled || viewer.isDestroyed()) return;
        const p = instrumentProvider(
          new Cesium.UrlTemplateImageryProvider({
            url: buildGibsUrlTemplate(gibsSpec, d),
            tilingScheme: new Cesium.WebMercatorTilingScheme(),
            minimumLevel: 1,
            maximumLevel: gibsSpec.maxLevel,
          }),
        );
        p.errorEvent.addEventListener((err) => {
          err.retry = false;
        });
        const l = new Cesium.ImageryLayer(p, {
          alpha: GLOBE_THEME.basemap.gibs.maxAlpha,
          brightness: GLOBE_THEME.basemap.gibs.brightness,
          contrast: GLOBE_THEME.basemap.gibs.contrast,
          saturation: GLOBE_THEME.basemap.gibs.saturation,
        });
        l.splitDirection = Cesium.SplitDirection.LEFT;
        viewer.imageryLayers.add(l, 1);
        added.push(l);
        setCompareSwipeLabel({ left: `GIBS ${d}`, right: imagerySource.toUpperCase() });
      } else if (compareSource === "s2" || compareSource === "s1" || compareSource === "landsat") {
        const col =
          compareSource === "s2"
            ? "sentinel-2-l2a"
            : compareSource === "s1"
              ? "sentinel-1-rtc"
              : "landsat-c2-l2";
        const m = compareSource === "s1" ? "sar" : "rgb";
        const pad = col === "sentinel-1-rtc" ? 0.5 : 0.35;
        const bbox = `${(hiResViewportCell.lon - pad).toFixed(3)},${(hiResViewportCell.lat - pad).toFixed(3)},${(hiResViewportCell.lon + pad).toFixed(3)},${(hiResViewportCell.lat + pad).toFixed(3)}`;
        const tvParam = liveMode ? new Date().toISOString() : tVCutoff || new Date().toISOString();
        try {
          const res = await fetch(
            `/api/live/hi-res?action=search&collection=${col}&mode=${m}&bbox=${encodeURIComponent(bbox)}&tv=${encodeURIComponent(tvParam)}`,
            { signal: controller.signal },
          );
          if (!res.ok || cancelled || viewer.isDestroyed()) return;
          const data = (await res.json()) as {
            mosaicTileUrl?: string | null;
            tileUrl?: string;
            bbox?: [number, number, number, number] | null;
            unionBbox?: [number, number, number, number] | null;
            acquiredAtUtc?: string | null;
          };
          const url = data.mosaicTileUrl || data.tileUrl;
          if (!url || cancelled || viewer.isDestroyed()) return;
          const bb = data.unionBbox ?? data.bbox;
          const rectangle =
            Array.isArray(bb) && bb.length === 4
              ? Cesium.Rectangle.fromDegrees(bb[0], bb[1], bb[2], bb[3])
              : undefined;
          const p = instrumentProvider(
            new Cesium.UrlTemplateImageryProvider({
              url,
              tilingScheme: new Cesium.WebMercatorTilingScheme(),
              minimumLevel: 9,
              maximumLevel: 14,
              rectangle,
            }),
          );
          p.errorEvent.addEventListener((err) => {
            err.retry = false;
          });
          const l = viewer.imageryLayers.addImageryProvider(p, 1);
          l.splitDirection = Cesium.SplitDirection.LEFT;
          added.push(l);
          setCompareSwipeLabel({
            left: `${compareSource.toUpperCase()} ${(data.acquiredAtUtc || "").slice(0, 10)}`,
            right: imagerySource.toUpperCase(),
          });
        } catch {
          // Silent abort/fail
        }
      }

      if (cancelled || viewer.isDestroyed()) {
        for (const l of added) {
          if (viewer.imageryLayers.contains(l)) viewer.imageryLayers.remove(l, true);
        }
        return;
      }
      compareSourceLayersRef.current = added;
      if (terminatorLayerRef.current && viewer.imageryLayers.contains(terminatorLayerRef.current)) {
        viewer.imageryLayers.raiseToTop(terminatorLayerRef.current);
      }
      if (labelLayerRef.current && viewer.imageryLayers.contains(labelLayerRef.current)) {
        viewer.imageryLayers.raiseToTop(labelLayerRef.current);
      }
      viewer.scene.requestRender();
    })();

    return () => {
      cancelled = true;
      controller.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [globalSwipe, compareSource, imagerySource, hiResViewportCell.lat, hiResViewportCell.lon, liveMode, tVCutoff, viewerReadyTick]);

  // Sync hysteresis when zooming via flyTo or toggling hiResEnabled directly
  useEffect(() => {
    setHiResInRange((prev) =>
      prev ? cameraReadout.altMeters <= 260_000 : cameraReadout.altMeters < 180_000,
    );
  }, [cameraReadout.altMeters]);

  // On-demand MPC STAC/TiTiler layer (Auto uses hysteresis 180/260km + fade 25->10km;
  // fixed S2 / S1 SAR / Landsat stay locked with zero auto-fallback to Esri or GIBS)
  const mpcLodAlpha = isFixedMpc
    ? 1.0
    : cameraReadout.altMeters >= 25_000
      ? 1.0
      : cameraReadout.altMeters <= 10_000
        ? 0.0
        : (cameraReadout.altMeters - 10_000) / (25_000 - 10_000);

  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (!Cesium || !viewer || viewer.isDestroyed()) return;

    const removeHiRes = () => {
      if (hiResAbortRef.current) {
        hiResAbortRef.current.abort();
        hiResAbortRef.current = null;
      }
      for (const layer of hiResLayersRef.current) {
        if (viewer.imageryLayers.contains(layer)) {
          viewer.imageryLayers.remove(layer, true);
        }
      }
      hiResLayersRef.current = [];
      lastHiResKeyRef.current = "";
    };

    type MpcCollectionId = "sentinel-2-l2a" | "sentinel-1-rtc" | "landsat-c2-l2";
    type MpcModeId = "rgb" | "swir" | "ir" | "mndwi" | "ndvi" | "ndwi" | "thermal" | "sar";

    let mpcCollection: MpcCollectionId | null = null;
    let mpcMode: MpcModeId | null = null;

    if (imagerySource === "s2") {
      mpcCollection = "sentinel-2-l2a";
      mpcMode = ["rgb", "swir", "ir", "mndwi", "ndvi", "ndwi"].includes(spectralMode)
        ? (spectralMode as MpcModeId)
        : "rgb";
    } else if (imagerySource === "s1") {
      mpcCollection = "sentinel-1-rtc";
      mpcMode = "sar";
    } else if (imagerySource === "landsat") {
      mpcCollection = "landsat-c2-l2";
      mpcMode = ["rgb", "swir", "ir", "thermal"].includes(spectralMode)
        ? (spectralMode as MpcModeId)
        : "rgb";
    } else if (imagerySource === "auto" && hiResEnabled && hiResInRange) {
      if (spectralMode === "thermal") {
        mpcCollection = "landsat-c2-l2";
        mpcMode = "thermal";
      } else if (spectralMode === "sar") {
        mpcCollection = "sentinel-1-rtc";
        mpcMode = "sar";
      } else if (
        ["auto", "rgb", "swir", "ir", "mndwi", "ndvi", "ndwi"].includes(spectralMode)
      ) {
        mpcCollection = "sentinel-2-l2a";
        mpcMode = spectralMode === "auto" ? "rgb" : (spectralMode as MpcModeId);
      }
    }

    if (!mpcCollection || !mpcMode) {
      removeHiRes();
      setHiResInfo(null);
      setHiResDateLabel(null);
      setHiResHighCloud(false);
      viewer.scene.requestRender();
      return;
    }

    if (!isFixedMpc && cameraReadout.altMeters < 15_000) {
      setHiResInfo("Static hi-res (Esri)");
      return;
    }

    if (isFixedMpc && cameraReadout.altMeters >= 1_800_000) {
      setHiResInfo(
        `${imagerySource === "s2" ? "S2 10m" : imagerySource === "s1" ? "S1 RTC" : "Landsat"} · zoom in (min z=9)`,
      );
      return;
    }

    const latCell = hiResViewportCell.lat;
    const lonCell = hiResViewportCell.lon;
    const tvParam = liveMode
      ? new Date().toISOString()
      : tVCutoff || new Date().toISOString();
    const key = `${mpcCollection}:${mpcMode}:${latCell}:${lonCell}:${tvParam.slice(0, 16)}`;
    if (lastHiResKeyRef.current === key) return;

    if (hiResAbortRef.current) {
      hiResAbortRef.current.abort();
    }
    // Clear previous source date immediately so switching sources never flashes stale dates
    setHiResDateLabel(null);
    setHiResHighCloud(false);
    setHiResInfo(
      `${mpcCollection === "sentinel-1-rtc" ? "S1 RTC" : mpcCollection === "landsat-c2-l2" ? "L8/9" : "S2 10m"} ${mpcMode.toUpperCase()} · loading…`,
    );
    const controller = new AbortController();
    hiResAbortRef.current = controller;
    const reqId = ++hiResReqIdRef.current;

    const pad = mpcCollection === "sentinel-1-rtc" ? 0.5 : 0.35;
    const bbox = `${(lonCell - pad).toFixed(3)},${(latCell - pad).toFixed(3)},${(lonCell + pad).toFixed(3)},${(latCell + pad).toFixed(3)}`;

    (async () => {
      try {
        const res = await fetch(
          `/api/live/hi-res?action=search&collection=${encodeURIComponent(mpcCollection!)}&bbox=${encodeURIComponent(bbox)}&mode=${encodeURIComponent(mpcMode!)}&tv=${encodeURIComponent(tvParam)}`,
          { signal: controller.signal },
        );
        if (!res.ok || reqId !== hiResReqIdRef.current || viewer.isDestroyed()) return;
        const data = (await res.json()) as {
          tileUrl?: string;
          mosaicTileUrl?: string | null;
          itemId?: string | null;
          bbox?: [number, number, number, number] | null;
          unionBbox?: [number, number, number, number] | null;
          collection?: string;
          acquiredAtUtc?: string | null;
          cloudCoverPct?: number | null;
          highCloud?: boolean;
          granuleCount?: number;
          items?: Array<{
            itemId: string;
            bbox?: [number, number, number, number] | null;
            tileUrl: string;
          }>;
        };
        if (reqId !== hiResReqIdRef.current || viewer.isDestroyed()) return;
        if (!data.tileUrl && !data.mosaicTileUrl) {
          removeHiRes();
          setHiResInfo("No recent MPC scene");
          setHiResDateLabel(null);
          setHiResHighCloud(false);
          return;
        }

        const isCloudy = Boolean(data.highCloud);
        const cloudFactor =
          hideMpcClouds && isCloudy
            ? 0.0
            : isCloudy && layerPriority === "newest" && !isFixedMpc
              ? 0.3
              : 1.0;
        const effAlpha =
          (isFixedMpc ? chipOpacityRef.current : Math.min(chipOpacityRef.current, 0.9)) *
          mpcLodAlpha *
          cloudFactor;

        const layersToAdd: Array<{
          url: string;
          bbox: [number, number, number, number] | null | undefined;
          credit: string;
        }> = [];

        if (data.mosaicTileUrl) {
          layersToAdd.push({
            url: data.mosaicTileUrl,
            bbox: data.unionBbox ?? data.bbox,
            credit: `MPC mosaic ${data.collection} (${data.granuleCount ?? 1} granules)`,
          });
        } else if (Array.isArray(data.items) && data.items.length > 0) {
          // Draw oldest -> newest so freshest granule stays on top in overlap zones
          for (let i = data.items.length - 1; i >= 0; i--) {
            const it = data.items[i];
            layersToAdd.push({
              url: it.tileUrl,
              bbox: it.bbox,
              credit: `MPC ${data.collection} ${it.itemId.slice(0, 18)}`,
            });
          }
        } else if (data.tileUrl) {
          layersToAdd.push({
            url: data.tileUrl,
            bbox: data.bbox,
            credit: `MPC ${data.collection} ${(data.itemId ?? "").slice(0, 18)}`,
          });
        }

        for (const oldLayer of hiResLayersRef.current) {
          if (viewer.imageryLayers.contains(oldLayer)) {
            viewer.imageryLayers.remove(oldLayer, true);
          }
        }
        const added: CesiumTypes.ImageryLayer[] = [];
        let insertIndex =
          1 + gibsLayersRef.current.length + gibsCompareLayersRef.current.length;

        for (const entry of layersToAdd) {
          const rectangle =
            Array.isArray(entry.bbox) && entry.bbox.length === 4
              ? Cesium.Rectangle.fromDegrees(
                  entry.bbox[0],
                  entry.bbox[1],
                  entry.bbox[2],
                  entry.bbox[3],
                )
              : undefined;
          const provider = instrumentProvider(
            new Cesium.UrlTemplateImageryProvider({
              url: entry.url,
              tilingScheme: new Cesium.WebMercatorTilingScheme(),
              tileWidth: 256,
              tileHeight: 256,
              minimumLevel: 9,
              maximumLevel: 14,
              rectangle,
              credit: entry.credit,
            }),
          );
          provider.errorEvent.addEventListener((err) => {
            err.retry = false;
          });
          const layer = viewer.imageryLayers.addImageryProvider(provider, insertIndex++);
          layer.alpha = effAlpha;
          layer.show = effAlpha > 0.02;
          layer.splitDirection =
            globalSwipe && compareSource && compareSource !== imagerySource
              ? Cesium.SplitDirection.RIGHT
              : Cesium.SplitDirection.NONE;
          added.push(layer);
        }

        hiResLayersRef.current = added;
        lastHiResKeyRef.current = key;
        setHiResHighCloud(isCloudy);

        // Keep verified R2 chips above dynamic MPC tiles, labels on top
        for (const cl of chipLayersRef.current) {
          if (viewer.imageryLayers.contains(cl)) viewer.imageryLayers.raiseToTop(cl);
        }
        if (labelLayerRef.current && viewer.imageryLayers.contains(labelLayerRef.current)) {
          viewer.imageryLayers.raiseToTop(labelLayerRef.current);
        }
        viewer.scene.requestRender();

        const dateLabel = data.acquiredAtUtc ? data.acquiredAtUtc.slice(0, 10) : "—";
        setHiResDateLabel(data.acquiredAtUtc ? data.acquiredAtUtc.slice(0, 10) : null);
        const srcTag =
          mpcCollection === "sentinel-1-rtc"
            ? "S1 RTC"
            : mpcCollection === "landsat-c2-l2"
              ? mpcMode === "thermal"
                ? "L8/9 TIR"
                : "L8/9"
              : "S2 10m";
        const mosTag = data.mosaicTileUrl ? ` · mosaic(${data.granuleCount ?? 2})` : "";
        const ccLabel =
          data.cloudCoverPct !== null && data.cloudCoverPct !== undefined
            ? ` · ${Math.round(data.cloudCoverPct)}% cld${isCloudy && !isFixedMpc ? " (dim)" : ""}`
            : "";
        setHiResInfo(`${srcTag} ${mpcMode.toUpperCase()} · ${dateLabel}${mosTag}${ccLabel}`);
      } catch (err) {
        if ((err as Error)?.name === "AbortError") return;
      }
    })();

    return () => {
      controller.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [imagerySource, hiResEnabled, spectralMode, isFixedMpc, hiResInRange, hiResViewportCell.lat, hiResViewportCell.lon, cameraReadout.altMeters, liveMode, tVCutoff, viewerReadyTick, hideMpcClouds, layerPriority, mpcLodAlpha]);

  // Instant in-place opacity + LOD alpha + close-range GSD auto-fade + label fade + show=false culling
  useEffect(() => {
    const gibsAlpha = Math.min(GLOBE_THEME.basemap.gibs.maxAlpha, chipOpacity * gibsLodAlpha);
    const gibsVisible = gibsAlpha > 0.02;
    for (const layer of gibsLayersRef.current) {
      layer.alpha = gibsAlpha;
      layer.show = gibsVisible;
    }
    for (const layer of gibsCompareLayersRef.current) {
      layer.alpha = gibsAlpha;
      layer.show = gibsVisible;
    }
    const cloudFactor =
      hideMpcClouds && hiResHighCloud
        ? 0.0
        : hiResHighCloud && layerPriority === "newest" && !isFixedMpc
          ? 0.3
          : 1.0;
    const mpcAlpha =
      (isFixedMpc ? chipOpacity : Math.min(chipOpacity, 0.9)) * mpcLodAlpha * cloudFactor;
    const Cesium = cesiumRef.current;
    for (const layer of hiResLayersRef.current) {
      layer.alpha = mpcAlpha;
      layer.show = mpcAlpha > 0.02;
      if (Cesium) {
        layer.splitDirection =
          globalSwipe && compareSource && compareSource !== imagerySource && isFixedMpc
            ? Cesium.SplitDirection.RIGHT
            : Cesium.SplitDirection.NONE;
      }
    }

    const viewer = viewerRef.current;
    const viewH =
      (viewer && !viewer.isDestroyed() ? viewer.canvas.clientHeight : 0) ||
      (typeof window !== "undefined" ? window.innerHeight : 900) ||
      900;
    const currentMpp =
      (2 * Math.max(100, cameraReadout.altMeters) * Math.tan(Math.PI / 6)) /
      Math.max(300, viewH);

    // Close-range GSD auto-fade in Smart LOD ("auto") mode so coarse S1/S2 chips never blur Esri ≤1m
    let nextFadeNotice: string | null = null;
    if (chipLayerMetaRef.current.length > 0) {
      for (const meta of chipLayerMetaRef.current) {
        if (imagerySource === "auto" && meta.gsdM > 0) {
          const fadeThreshold =
            meta.gsdM / GLOBE_THEME.basemap.chipCloseRangeFade.autoFadeRatio;
          if (currentMpp < fadeThreshold) {
            const ratio = Math.max(0, Math.min(1, currentMpp / fadeThreshold));
            meta.layer.alpha = Math.max(
              GLOBE_THEME.basemap.chipCloseRangeFade.minFadedAlpha,
              chipOpacity * ratio,
            );
            nextFadeNotice = `R2 chip faded · ${Math.round(meta.gsdM)}m GSD`;
          } else {
            meta.layer.alpha = chipOpacity;
          }
        } else {
          // Explicit imagerySource === "r2" or Esri Change overlay honors full chipOpacity
          meta.layer.alpha = chipOpacity;
        }
      }
    } else {
      for (const layer of chipLayersRef.current) {
        layer.alpha = chipOpacity;
      }
    }
    setR2FadeNotice((prev) => (prev === nextFadeNotice ? prev : nextFadeNotice));

    if (labelLayerRef.current) {
      const alt = cameraReadout.altMeters;
      const hasActiveChip = chipLayersRef.current.length > 0 && alt < 250_000;
      const baseLabelAlpha = hasActiveChip
        ? GLOBE_THEME.basemap.labels.chipZoomAlpha
        : GLOBE_THEME.basemap.labels.defaultAlpha;
      labelLayerRef.current.alpha =
        alt >= 5_000
          ? baseLabelAlpha
          : alt <= 1_500
            ? 0.08
            : 0.08 + ((alt - 1_500) / 3_500) * Math.max(0, baseLabelAlpha - 0.08);
    }
    if (viewer && !viewer.isDestroyed()) {
      viewer.scene.requestRender();
    }
  }, [chipOpacity, gibsLodAlpha, mpcLodAlpha, hideMpcClouds, hiResHighCloud, layerPriority, isFixedMpc, cameraReadout.altMeters, globalSwipe, compareSource, imagerySource]);

  // Build & continuously propagate satellites, swaths, and orbit tracks
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    const satDs = satDsRef.current;
    const orbitDs = orbitDsRef.current;
    if (!Cesium || !viewer || !satDs || !orbitDs || viewer.isDestroyed()) return;

    const getSimNowMs = () => {
      const anchor = simClockAnchorRef.current;
      return anchor.frozen ? anchor.simMs : anchor.simMs + (performance.now() - anchor.perfMs);
    };

    const rebuildOrbitTracks = (simMs: number) => {
      if (!orbitDs || viewer.isDestroyed()) return;
      const showOrbits = enabledLayersRef.current.orbits !== false;
      orbitDs.entities.removeAll();
      if (!showOrbits) return;

      const centerDate = new Date(simMs);
      const selectedId = selectedNoradRef.current;
      orbitDs.entities.suspendEvents();
      try {
        for (const entry of compiledSats) {
          const isSelected = selectedId === entry.record.norad_id;
          const baseColor = Cesium.Color.fromCssColorString(entry.colorHex);
          const tracks = computeOrbitTracks(entry.satrec, centerDate, 45, 65, 1.5);

          tracks.past.forEach((seg, segIdx) => {
            const flat: number[] = [];
            for (const p of seg) flat.push(p.lon, p.lat, p.altMeters);
            orbitDs.entities.add({
              id: `orbit_past:${entry.record.norad_id}:${segIdx}`,
              polyline: {
                positions: Cesium.Cartesian3.fromDegreesArrayHeights(flat),
                width: isSelected
                  ? GLOBE_THEME.orbits.selectedWidthPast
                  : GLOBE_THEME.orbits.restWidthPast,
                material: baseColor.withAlpha(
                  isSelected
                    ? GLOBE_THEME.orbits.selectedAlphaPast
                    : GLOBE_THEME.orbits.restAlphaPast,
                ),
                arcType: Cesium.ArcType.NONE,
              },
            });
          });

          tracks.future.forEach((seg, segIdx) => {
            const flat: number[] = [];
            for (const p of seg) flat.push(p.lon, p.lat, p.altMeters);
            orbitDs.entities.add({
              id: `orbit_fut:${entry.record.norad_id}:${segIdx}`,
              polyline: {
                positions: Cesium.Cartesian3.fromDegreesArrayHeights(flat),
                width: isSelected
                  ? GLOBE_THEME.orbits.selectedWidthFuture
                  : GLOBE_THEME.orbits.restWidthFuture,
                material: new Cesium.PolylineDashMaterialProperty({
                  color: baseColor.withAlpha(
                    isSelected
                      ? GLOBE_THEME.orbits.selectedAlphaFuture
                      : GLOBE_THEME.orbits.restAlphaFuture,
                  ),
                  dashLength: GLOBE_THEME.orbits.dashLength,
                }),
                arcType: Cesium.ArcType.NONE,
              },
            });
          });
        }
      } finally {
        orbitDs.entities.resumeEvents();
      }
      lastOrbitRefreshRef.current = { simMs, perfMs: performance.now() };
    };

    const states = satStatesRef.current;
    states.clear();
    satDs.entities.removeAll();

    for (const k of Array.from(hoverLookupRef.current.keys())) {
      if (k.startsWith("sat:")) hoverLookupRef.current.delete(k);
    }

    const initPerf = performance.now();
    const initSimMs = getSimNowMs();
    const initDate = new Date(initSimMs);
    const scratchSatPos = new Cesium.Cartesian3();
    const scratchGroundPos = new Cesium.Cartesian3();

    const interpolate = (
      state: SatDynamicState,
      from: CesiumTypes.Cartesian3,
      to: CesiumTypes.Cartesian3,
      out: CesiumTypes.Cartesian3,
    ) => {
      const span = Math.max(1, state.nextPerfMs - state.prevPerfMs);
      const t = Math.max(0, Math.min(1, (performance.now() - state.prevPerfMs) / span));
      return Cesium.Cartesian3.lerp(from, to, t, out);
    };

    satDs.entities.suspendEvents();
    try {
      for (const entry of compiledSats) {
        const geo = propagateGeodetic(entry.satrec, initDate);
        if (!geo) continue;

        const satPos = Cesium.Cartesian3.fromDegrees(geo.lon, geo.lat, geo.altMeters);
        const groundPos = Cesium.Cartesian3.fromDegrees(geo.lon, geo.lat, 500);
        const state: SatDynamicState = {
          entry,
          prevPos: satPos.clone(),
          nextPos: satPos.clone(),
          prevGround: groundPos.clone(),
          nextGround: groundPos.clone(),
          prevPerfMs: initPerf,
          nextPerfMs: initPerf + SAT_TICK_MS,
          altMeters: geo.altMeters,
        };
        states.set(entry.record.norad_id, state);

        const isSelected = selectedNoradId === entry.record.norad_id;
        const baseColor = Cesium.Color.fromCssColorString(entry.colorHex);

        hoverLookupRef.current.set(`sat:${entry.record.norad_id}`, {
          kind: "Satellite",
          title: entry.record.name,
          subtitle: `${entry.record.sensor_class} · ${Math.round(geo.altMeters / 1000)} km · ${entry.record.swath_km} km swath`,
          accent: entry.colorHex,
        });

        const satPosProp = new Cesium.CallbackPositionProperty((_time, result) => {
          const s = satStatesRef.current.get(entry.record.norad_id);
          if (!s) return satPos;
          return interpolate(s, s.prevPos, s.nextPos, result ?? scratchSatPos);
        }, false);

        const groundPosProp = new Cesium.CallbackPositionProperty((_time, result) => {
          const s = satStatesRef.current.get(entry.record.norad_id);
          if (!s) return groundPos;
          return interpolate(s, s.prevGround, s.nextGround, result ?? scratchGroundPos);
        }, false);

        const tel = computeSatelliteTelemetry(entry.satrec, initDate);
        const headingRad = tel ? -((tel.headingDeg * Math.PI) / 180) : 0;

        satDs.entities.add({
          id: `sat:${entry.record.norad_id}`,
          position: satPosProp,
          billboard: {
            image: getSatelliteIconDataUrl(entry.record.sensor_class, isSelected),
            width: isSelected ? 30 : 22,
            height: isSelected ? 30 : 22,
            rotation: headingRad,
            alignedAxis: Cesium.Cartesian3.UNIT_Z,
            disableDepthTestDistance: 0,
          },
          label: {
            text: entry.shortLabel,
            font: isSelected
              ? "600 11px 'IBM Plex Mono', ui-monospace, monospace"
              : "500 11px 'IBM Plex Mono', ui-monospace, monospace",
            fillColor: isSelected
              ? Cesium.Color.fromCssColorString("#E8ECF1")
              : baseColor.withAlpha(0.88),
            outlineColor: Cesium.Color.fromCssColorString(GLOBE_THEME.scene.backgroundColor),
            outlineWidth: 2.6,
            style: Cesium.LabelStyle.FILL_AND_OUTLINE,
            pixelOffset: new Cesium.Cartesian2(14, -7),
            horizontalOrigin: Cesium.HorizontalOrigin.LEFT,
            verticalOrigin: Cesium.VerticalOrigin.CENTER,
            distanceDisplayCondition: new Cesium.DistanceDisplayCondition(
              0,
              isSelected ? 45_000_000 : 28_000_000,
            ),
          },
        });

        if (enabledLayersRef.current.swaths !== false) {
          satDs.entities.add({
            id: `sat_swath:${entry.record.norad_id}`,
            position: groundPosProp,
            ellipse: {
              semiMajorAxis: entry.swathRadiusMeters,
              semiMinorAxis: entry.swathRadiusMeters,
              height: 400,
              fill: true,
              material: baseColor.withAlpha(isSelected ? 0.14 : 0.05),
              outline: true,
              outlineColor: baseColor.withAlpha(isSelected ? 0.72 : 0.22),
              outlineWidth: isSelected ? 1.4 : 0.85,
            },
          });

          satDs.entities.add({
            id: `sat_tether:${entry.record.norad_id}`,
            polyline: {
              positions: new Cesium.CallbackProperty(() => {
                const s = satStatesRef.current.get(entry.record.norad_id);
                if (!s) return [satPos, groundPos];
                const curSat = interpolate(s, s.prevPos, s.nextPos, new Cesium.Cartesian3());
                const curGnd = interpolate(s, s.prevGround, s.nextGround, new Cesium.Cartesian3());
                return [curSat, curGnd];
              }, false),
              width: isSelected ? 1.25 : 0.65,
              material: baseColor.withAlpha(isSelected ? 0.56 : 0.14),
              arcType: Cesium.ArcType.NONE,
            },
          });
        }
      }
    } finally {
      satDs.entities.resumeEvents();
    }

    rebuildOrbitTracks(initSimMs);

    const tick = () => {
      if (viewer.isDestroyed()) return;
      const nowPerf = performance.now();
      const simMs = getSimNowMs();
      const simDate = new Date(simMs);
      viewer.clock.currentTime = Cesium.JulianDate.fromDate(simDate);

      for (const entry of compiledSatsRef.current) {
        const s = satStatesRef.current.get(entry.record.norad_id);
        if (!s) continue;
        const geo = propagateGeodetic(entry.satrec, simDate);
        if (!geo) continue;

        const nextPos = Cesium.Cartesian3.fromDegrees(geo.lon, geo.lat, geo.altMeters);
        const nextGround = Cesium.Cartesian3.fromDegrees(geo.lon, geo.lat, 500);
        const jumpMeters = Cesium.Cartesian3.distance(s.nextPos, nextPos);

        if (jumpMeters > 2_000_000 || simClockAnchorRef.current.frozen) {
          s.prevPos = nextPos.clone();
          s.nextPos = nextPos;
          s.prevGround = nextGround.clone();
          s.nextGround = nextGround;
        } else {
          s.prevPos = s.nextPos;
          s.nextPos = nextPos;
          s.prevGround = s.nextGround;
          s.nextGround = nextGround;
        }
        s.prevPerfMs = nowPerf;
        s.nextPerfMs = nowPerf + SAT_TICK_MS;
        s.altMeters = geo.altMeters;
      }

      const last = lastOrbitRefreshRef.current;
      if (
        Math.abs(simMs - last.simMs) > 25_000 ||
        (!simClockAnchorRef.current.frozen && nowPerf - last.perfMs > ORBIT_REFRESH_MS)
      ) {
        rebuildOrbitTracks(simMs);
      }

      // Track Sat camera lock when user activates Track Sat
      if (trackSatRef.current !== null && !viewer.isDestroyed()) {
        const ts = satStatesRef.current.get(trackSatRef.current);
        if (ts) {
          const geo = propagateGeodetic(ts.entry.satrec, simDate);
          if (geo) {
            viewer.camera.setView({
              destination: Cesium.Cartesian3.fromDegrees(
                geo.lon,
                geo.lat,
                Math.max(2_200_000, geo.altMeters + 2_200_000),
              ),
            });
          }
        }
      }

      // Under requestRenderMode, only trigger re-renders when orbital altitudes are actually visible
      const camAlt = viewer.camera.positionCartographic?.height ?? 0;
      if (camAlt > 300_000 || trackSatRef.current !== null) {
        viewer.scene.requestRender();
      }
    };

    const timer = window.setInterval(tick, SAT_TICK_MS);
    return () => window.clearInterval(timer);
  }, [
    compiledSats,
    viewerReadyTick,
    selectedNoradId,
    simTimeIso,
    enabledLayers.orbits,
    enabledLayers.swaths,
  ]);

  // Render ROI boundaries as crisp 1px–1.5px outlines ONLY (zero opaque blue fill covering imagery)
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    const roiDs = roiDsRef.current;
    if (!Cesium || !viewer || !roiDs || viewer.isDestroyed()) return;

    const showH3 = enabledLayers.h3 !== false;
    const refMs = parseSimBaseMs(simTimeIso);

    roiDs.entities.removeAll();
    for (const k of Array.from(hoverLookupRef.current.keys())) {
      if (k.startsWith("roi:")) hoverLookupRef.current.delete(k);
    }

    roiDs.entities.suspendEvents();
    try {
      for (const roi of rois) {
        const evt = surprise?.latest_by_roi?.[roi.roi_id];
        const nextPass = passes?.next_pass_by_roi?.[roi.roi_id];
        const { hex, label: statusLabel } = getRoiColorHex({
          mode: roiColorMode,
          event: evt,
          nextPass,
          refMs,
        });
        const isSelected = selectedRoiId === roi.roi_id;
        const isHovered = hoveredRoiId === roi.roi_id;
        const baseColor = Cesium.Color.fromCssColorString(hex);
        const outlineColor = isSelected
          ? Cesium.Color.fromCssColorString("#E6E9ED")
          : isHovered
            ? Cesium.Color.fromCssColorString("#E6E9ED").withAlpha(0.85)
            : baseColor.withAlpha(0.72);

        const topChip = topMosaicByRoi.get(roi.roi_id);
        const ageText =
          topChip && topChip.ageDeltaDays !== null
            ? topChip.ageDeltaDays === 0
              ? `${topChip.sensor === "SAR_C" ? "S1" : "S2"} today`
              : `${topChip.sensor === "SAR_C" ? "S1" : "S2"} ${topChip.ageDeltaDays > 0 ? `+${topChip.ageDeltaDays}` : topChip.ageDeltaDays}d vs GIBS`
            : null;
        const fbText = topChip?.fallbackLabel ?? null;

        hoverLookupRef.current.set(`roi:${roi.roi_id}`, {
          kind: roi.category.replace("_", " "),
          title: roi.name,
          subtitle: [
            roi.country,
            statusLabel,
            ageText,
            fbText,
          ]
            .filter(Boolean)
            .join(" · "),
          accent: fbText ? "#B89352" : hex,
        });

        if (showH3) {
          const flatRing = normalizePolygonRing(roi.h3_r5_boundary);
          if (flatRing.length >= 6) {
            // Near-invisible hit target so clicking inside the boundary selects the ROI
            // without tinting or obscuring the satellite imagery underneath.
            roiDs.entities.add({
              id: `roi_hit:${roi.roi_id}`,
              polygon: {
                hierarchy: new Cesium.PolygonHierarchy(
                  Cesium.Cartesian3.fromDegreesArray(flatRing),
                ),
                height: 20,
                material: Cesium.Color.WHITE.withAlpha(0.004),
                outline: false,
              },
            });

            // Razor-sharp hairline boundary stroke (1px normal, 1.5px hover/selected)
            const closedRing = closeFlatRingDegrees(flatRing);
            roiDs.entities.add({
              id: `roi_ring:${roi.roi_id}`,
              polyline: {
                positions: Cesium.Cartesian3.fromDegreesArray(closedRing),
                width: isSelected ? 1.5 : isHovered ? 1.35 : 1.0,
                material: outlineColor,
                clampToGround: true,
              },
            });
          }

          // When selected, hovered, or showing an explicit fallback chip, draw the exact bbox frame
          if ((isSelected || isHovered || Boolean(fbText)) && roi.bbox?.length === 4) {
            const [w, s, e, n] = roi.bbox;
            const bboxStroke = fbText
              ? "#B89352"
              : isSelected
                ? "#E6E9ED"
                : "#8A939E";
            roiDs.entities.add({
              id: `roi_bbox:${roi.roi_id}`,
              polyline: {
                positions: Cesium.Cartesian3.fromDegreesArray([w, s, e, s, e, n, w, n, w, s]),
                width: isSelected ? 1.4 : fbText ? 1.2 : 1.0,
                material: new Cesium.PolylineDashMaterialProperty({
                  color: Cesium.Color.fromCssColorString(bboxStroke).withAlpha(fbText ? 0.92 : 0.8),
                  dashLength: 10,
                }),
                clampToGround: true,
              },
            });
          }
        }

        const isHighPriority =
          isSelected ||
          isHovered ||
          (roiColorMode === "surprise" && (evt?.max_abs_surprise ?? 0) >= 2.0);

        const labelSuffix = [statusLabel, ageText, fbText].filter(Boolean).join(" · ");

        // When Global Atlas is active, GPU PointPrimitiveCollection/LabelCollection renders all 337 ROI markers & decluttered labels
        if (!atlas) {
          roiDs.entities.add({
            id: `roi:${roi.roi_id}`,
            position: Cesium.Cartesian3.fromDegrees(roi.lon, roi.lat, 500),
            point: {
              pixelSize: isSelected ? 7 : isHighPriority ? 5.5 : 4.5,
              color: isSelected ? Cesium.Color.fromCssColorString("#E6E9ED") : baseColor,
              outlineColor: Cesium.Color.fromCssColorString("#0B0D10"),
              outlineWidth: 1.5,
            },
            label: {
              text: isSelected ? `${roi.name}  ·  ${labelSuffix}` : roi.name,
              font: isSelected
                ? GLOBE_THEME.labels.fontSelected
                : GLOBE_THEME.labels.fontActive,
              fillColor: isSelected
                ? Cesium.Color.fromCssColorString(GLOBE_THEME.labels.fillPrimary)
                : Cesium.Color.fromCssColorString(GLOBE_THEME.labels.fillDefault),
              outlineColor: Cesium.Color.fromCssColorString(GLOBE_THEME.labels.outlineColor),
              outlineWidth: GLOBE_THEME.labels.outlineWidth,
              style: Cesium.LabelStyle.FILL_AND_OUTLINE,
              pixelOffset: new Cesium.Cartesian2(0, -10),
              horizontalOrigin: Cesium.HorizontalOrigin.CENTER,
              verticalOrigin: Cesium.VerticalOrigin.BOTTOM,
              distanceDisplayCondition: new Cesium.DistanceDisplayCondition(
                0,
                isHighPriority ? 26_000_000 : 8_000_000,
              ),
            },
          });
        }
      }
    } finally {
      roiDs.entities.resumeEvents();
    }
  }, [
    rois,
    passes,
    surprise,
    roiColorMode,
    selectedRoiId,
    hoveredRoiId,
    enabledLayers.h3,
    simTimeIso,
    topMosaicByRoi,
    atlas,
    viewerReadyTick,
  ]);

  // Render restrained What-If impact rings (no flashing neon glow)
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    const whatIfDs = whatIfDsRef.current;
    if (!Cesium || !viewer || !whatIfDs || viewer.isDestroyed()) return;

    whatIfDs.entities.removeAll();
    if (!whatIfResult || whatIfResult.topImpacted.length === 0) return;

    const roiById = new Map(rois.map((r) => [r.roi_id, r]));
    const nodeById = new Map((graph?.nodes ?? []).map((n) => [n.node_id, n]));
    const maxAbs = Math.max(
      0.01,
      ...whatIfResult.topImpacted.map((item) => Math.abs(item.deltaX)),
    );

    whatIfDs.entities.suspendEvents();
    try {
      whatIfResult.topImpacted.forEach((impact) => {
        const roi = impact.roiId ? roiById.get(impact.roiId) : undefined;
        const node = nodeById.get(impact.nodeId);
        const lat = roi?.lat ?? node?.lat ?? null;
        const lon = roi?.lon ?? node?.lon ?? null;
        if (lat === null || lon === null || !Number.isFinite(lat) || !Number.isFinite(lon)) {
          return;
        }

        const isDisruption = impact.deltaX < 0;
        const baseColor = Cesium.Color.fromCssColorString(isDisruption ? "#B85D56" : "#6B9E78");
        const norm = Math.min(1, Math.abs(impact.deltaX) / maxAbs);
        const baseRadiusM = 110_000 + norm * 320_000;
        const targetEntityId = impact.roiId ? `whatif:${impact.roiId}` : `whatif_node:${impact.nodeId}`;

        whatIfDs.entities.add({
          id: targetEntityId,
          position: Cesium.Cartesian3.fromDegrees(lon, lat, 1200),
          ellipse: {
            semiMajorAxis: baseRadiusM,
            semiMinorAxis: baseRadiusM,
            height: 1200,
            material: baseColor.withAlpha(0.06 + norm * 0.08),
            outline: true,
            outlineColor: baseColor.withAlpha(0.85),
            outlineWidth: impact.nodeId === whatIfResult.shockNodeId ? 1.8 : 1.1,
          },
        });

        if (impact.nodeId === whatIfResult.shockNodeId) {
          whatIfDs.entities.add({
            id: `whatif_epicenter:${impact.nodeId}`,
            position: Cesium.Cartesian3.fromDegrees(lon, lat, 1500),
            ellipse: {
              semiMajorAxis: baseRadiusM * 0.36,
              semiMinorAxis: baseRadiusM * 0.36,
              height: 1500,
              fill: false,
              outline: true,
              outlineColor: Cesium.Color.fromCssColorString("#E6E9ED").withAlpha(0.85),
              outlineWidth: 1.5,
            },
          });
        }
      });
    } finally {
      whatIfDs.entities.resumeEvents();
    }
  }, [whatIfResult, rois, graph, viewerReadyTick]);

  // Flat hairline supply-chain arcs (zero neon glow)
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    const arcDs = arcDsRef.current;
    if (!Cesium || !viewer || !arcDs || viewer.isDestroyed()) return;

    arcDs.entities.removeAll();
    // When Global Atlas is loaded, useGlobalAtlasLayers renders all 294 typed routed arcs instead
    if (atlas || !enabledLayers.arcs || !graph) return;

    const roiById = new Map(rois.map((r) => [r.roi_id, r]));
    const coordByNode = new Map<string, { lat: number; lon: number }>();
    for (const node of graph.nodes) {
      if (node.lat !== null && node.lon !== null && Number.isFinite(node.lat) && Number.isFinite(node.lon)) {
        coordByNode.set(node.node_id, { lat: node.lat, lon: node.lon });
      } else if (node.roi_id) {
        const roi = roiById.get(node.roi_id);
        if (roi) coordByNode.set(node.node_id, { lat: roi.lat, lon: roi.lon });
      }
    }

    const impactedSet = whatIfResult ? new Set(Object.keys(whatIfResult.deltaByNode)) : null;

    arcDs.entities.suspendEvents();
    try {
      for (const edge of graph.edges) {
        if (edge.src === edge.dst) continue;
        const a = coordByNode.get(edge.src);
        const b = coordByNode.get(edge.dst);
        if (!a || !b) continue;

        const segments = buildGreatCircleArc(a.lat, a.lon, b.lat, b.lon, 26);
        if (segments.length === 0) continue;

        const isHighlighted = Boolean(
          impactedSet && impactedSet.has(edge.src) && impactedSet.has(edge.dst),
        );
        const rawColor =
          edge.signed_weight < 0
            ? "#B85D56"
            : EDGE_CHANNEL_COLORS[edge.channel] ?? "#6C9BC2";
        const color = Cesium.Color.fromCssColorString(rawColor);

        segments.forEach((seg, segIdx) => {
          const flat: number[] = [];
          for (const p of seg) flat.push(p.lon, p.lat, p.altMeters);
          arcDs.entities.add({
            id: `arc:${edge.edge_id}:${segIdx}`,
            polyline: {
              positions: Cesium.Cartesian3.fromDegreesArrayHeights(flat),
              width: isHighlighted ? 1.8 : 0.9,
              material: color.withAlpha(isHighlighted ? 0.72 : 0.24),
              arcType: Cesium.ArcType.NONE,
            },
          });
        });
      }
    } finally {
      arcDs.entities.resumeEvents();
    }
  }, [enabledLayers.arcs, graph, rois, whatIfResult, atlas, viewerReadyTick]);

  // Global Atlas 337 ROIs, 294 typed routed arcs, 735 subsea cables, USGS/EONET hazards, solar terminator & projection mode
  const terminatorMinuteMs = Math.floor(hudClockMs / 60_000) * 60_000;
  useGlobalAtlasLayers({
    Cesium: cesiumRef.current,
    viewer: viewerRef.current,
    viewerReadyTick,
    atlas,
    activeCategories,
    activeChannel,
    arcMode,
    animateFlow,
    showAtlas: enabledLayers.atlas !== false,
    showArcs: enabledLayers.arcs !== false,
    showSubsea,
    showTerminator,
    showHazards,
    subsea,
    hazards,
    hazardAlerts,
    atlasShock,
    selectedRoiId,
    hoveredRoiId,
    simTimeMs: terminatorMinuteMs,
    projectionMode,
    labelLayerRef,
    terminatorLayerRef,
  });

  // Switchable live intelligence layers
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    const layerDs = layerDsRef.current;
    if (!Cesium || !viewer || !layerDs || viewer.isDestroyed()) return;

    layerDs.entities.removeAll();
    layerItemsLookupRef.current.clear();
    for (const k of Array.from(hoverLookupRef.current.keys())) {
      if (k.startsWith("layer:")) hoverLookupRef.current.delete(k);
    }

    if (!layers) return;

    layerDs.entities.suspendEvents();
    try {
      for (const layerId of SUPPORTED_LIVE_LAYERS) {
        const forceFirms = layerId === "firms" && imagerySource === "esri" && changeOverlay;
        if (!enabledLayers[layerId] && !forceFirms) continue;
        const snapshot = layers.layers[layerId];
        if (!snapshot || !snapshot.items?.length) continue;

        const style = LAYER_STYLE[layerId] ?? {
          color: "#6C9BC2",
          label: layerId,
          pixelSize: 5,
          shape: "circle" as const,
        };
        const iconUrl = getMarkerIcon(style.color, style.shape);

        for (const item of snapshot.items) {
          if (!Number.isFinite(item.lat) || !Number.isFinite(item.lon)) continue;
          const entityId = `layer:${layerId}:${item.item_id}`;
          const scale = Math.max(0.7, Math.min(1.25, 0.78 + (item.severity ?? 0.5) * 0.32));

          layerItemsLookupRef.current.set(entityId, {
            layerId,
            layerLabel: snapshot.label || style.label,
            color: style.color,
            item,
          });
          hoverLookupRef.current.set(entityId, {
            kind: style.label,
            title: item.label,
            subtitle: `Severity ${Number(item.severity ?? 0).toFixed(2)}`,
            accent: style.color,
          });

          layerDs.entities.add({
            id: entityId,
            position: Cesium.Cartesian3.fromDegrees(item.lon, item.lat, 1200),
            billboard: {
              image: iconUrl,
              scale,
              verticalOrigin: Cesium.VerticalOrigin.CENTER,
              horizontalOrigin: Cesium.HorizontalOrigin.CENTER,
            },
          });
        }
      }
    } finally {
      layerDs.entities.resumeEvents();
    }
  }, [layers, enabledLayers, imagerySource, changeOverlay, viewerReadyTick]);

  // Smooth flyTo framing ROI bbox in the unobstructed map viewport
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (!Cesium || !viewer || !focusTarget || viewer.isDestroyed()) return;
    if (lastFocusNonceRef.current === focusTarget.nonce) return;
    lastFocusNonceRef.current = focusTarget.nonce;
    lastHoverIdRef.current = null;
    setHoverReadout(null);
    setHoveredRoiId(null);
    setCursorTelemetry(null);

    let destLon = focusTarget.lon;
    let destLat = focusTarget.lat;
    let destAlt = focusTarget.altMeters ?? 280_000;

    if (focusTarget.bbox && focusTarget.bbox.length === 4) {
      const viewportWidthPx = viewer.canvas.clientWidth || window.innerWidth;
      const computed = computeBboxFlyToTarget({
        bbox: focusTarget.bbox,
        leftInsetPx: focusTarget.leftInsetPx ?? 0,
        rightInsetPx: focusTarget.rightInsetPx ?? 0,
        viewportWidthPx,
      });
      destLon = computed.lon;
      destLat = computed.lat;
      if (focusTarget.altMeters === undefined) {
        destAlt = computed.altMeters;
      }
    }

    viewer.camera.cancelFlight();
    viewer.camera.flyTo({
      destination: Cesium.Cartesian3.fromDegrees(destLon, destLat, destAlt),
      duration: 1.05,
      easingFunction: Cesium.EasingFunction.CUBIC_IN_OUT,
    });
  }, [focusTarget, viewerReadyTick]);

  const activeLayerCount = useMemo(
    () =>
      SUPPORTED_LIVE_LAYERS.reduce((acc, key) => {
        if (!enabledLayers[key]) return acc;
        return acc + (layers?.layers[key]?.items?.length ?? 0);
      }, 0),
    [enabledLayers, layers],
  );

  // Approximate ground sample distance (m/px) for current camera altitude
  const viewportHeightPx =
    (typeof window !== "undefined" ? viewerRef.current?.canvas?.clientHeight || window.innerHeight : 900) || 900;
  const metersPerPx = (2 * Math.max(100, cameraReadout.altMeters) * Math.tan(Math.PI / 6)) / Math.max(300, viewportHeightPx);
  const mppLabel =
    metersPerPx >= 1000
      ? `${(metersPerPx / 1000).toFixed(1)} km/px`
      : metersPerPx >= 10
        ? `${Math.round(metersPerPx)} m/px`
        : `${metersPerPx.toFixed(1)} m/px`;

  // Zoom-range honesty pill for hard-locked sources (no silent fallback to Esri)
  const approxZ = Math.round(
    Math.log2(
      (156543.03 * Math.max(0.15, Math.cos((cameraReadout.lat * Math.PI) / 180))) /
        Math.max(0.1, metersPerPx),
    ),
  );
  const zoomRangePill = (() => {
    if (imagerySource === "s2") {
      if (approxZ < 9) return "Zoom in (min z=9)";
      if (approxZ > 14) return "Overzoomed from native 10m";
    } else if (imagerySource === "s1") {
      if (approxZ < 9) return "Zoom in (min z=9)";
      if (approxZ > 14) return "Overzoomed from native 10–20m";
    } else if (imagerySource === "landsat") {
      if (approxZ < 9) return "Zoom in (min z=9)";
      if (approxZ > 14)
        return spectralMode === "thermal"
          ? "Overzoomed from native 100m TIR"
          : "Overzoomed from native 30m";
    } else if (imagerySource === "gibs") {
      const maxG = spectralMode === "night" ? 8 : 9;
      if (approxZ > maxG) return "Overzoomed from native 375m";
    }
    return null;
  })();

  const swipeBanner =
    globalSwipe && gibsSwipeDates
      ? { left: `T_v−7d · ${gibsSwipeDates.left}`, right: `T_v · ${gibsSwipeDates.right}` }
      : globalSwipe && imagerySource === "r2"
        ? { left: "R2 · T_t−1 (prev)", right: "R2 · T_t (latest)" }
        : globalSwipe && compareSwipeLabel
          ? compareSwipeLabel
          : null;

  const clearMeasurement = () => {
    measurePointsRef.current = [];
    setMeasureLabel(null);
    setMeasureHasPoints(false);
    if (measureDsRef.current) {
      measureDsRef.current.entities.removeAll();
      viewerRef.current?.scene.requestRender();
    }
  };

  const selectedTopChip = selectedRoiId ? topMosaicByRoi.get(selectedRoiId) : undefined;
  const effectiveSourceBadge =
    imagerySource === "esri"
      ? changeOverlay
        ? "Esri · static ≤1m + Change"
        : "Esri · static ≤1m"
      : imagerySource === "s2"
        ? `S2 · 10m · ${hiResDateLabel ?? (cameraReadout.altMeters >= 1_800_000 ? "zoom <1800km" : "loading")}`
        : imagerySource === "s1"
          ? `S1 RTC · 10–20m · ${hiResDateLabel ?? (cameraReadout.altMeters >= 1_800_000 ? "zoom <1800km" : "loading")}`
          : imagerySource === "landsat"
            ? `Landsat · ${spectralMode === "thermal" ? "100m TIR" : "30m"} · ${hiResDateLabel ?? (cameraReadout.altMeters >= 1_800_000 ? "zoom <1800km" : "loading")}`
            : imagerySource === "gibs"
              ? `GIBS · 375m · ${gibsEffectiveDate ?? "loading"}`
              : imagerySource === "r2"
                ? `R2 · SHA-256 · ${selectedTopChip?.acquiredAtUtc.slice(0, 10) ?? `${mosaicEntries.length} chips`}`
                : selectedTopChip && cameraReadout.altMeters < 180_000 && enabledLayers.chips !== false
                  ? `R2 · ${selectedTopChip.acquiredAtUtc.slice(0, 10)}`
                  : hiResEnabled && hiResDateLabel && mpcLodAlpha > 0.15 && !(hideMpcClouds && hiResHighCloud)
                    ? `${spectralMode === "thermal" ? "Landsat 100m TIR" : spectralMode === "sar" ? "S1 RTC 10–20m" : "S2 10m"} · ${hiResDateLabel}`
                    : modeSpec.gibs && gibsEffectiveDate && gibsLodAlpha > 0.15
                      ? `GIBS · 375m · ${gibsEffectiveDate}`
                      : "Esri · static ≤1m";

  return (
    <div className="relative h-full w-full overflow-hidden bg-canvas select-none">
      <div ref={containerRef} className="absolute inset-0 h-full w-full" />

      {/* Native Cesium full-screen Swipe hairline divider (T_v-7d/T_v, R2 T_t-1/T_t, or Source A/B) */}
      {swipeBanner && !webglError && (
        <>
          <div
            className="pointer-events-none absolute inset-y-0 z-10 w-px bg-ink/85"
            style={{ left: `${globalSplitPct}%` }}
          >
            <div className="absolute left-1/2 top-1/2 h-8 w-3 -translate-x-1/2 -translate-y-1/2 rounded-[1px] border border-ink/80 bg-canvas/90" />
          </div>
          <input
            type="range"
            min={5}
            max={95}
            value={globalSplitPct}
            onChange={(e) => setGlobalSplitPct(Number(e.target.value))}
            aria-label="Global swipe comparison divider"
            className="absolute inset-y-0 z-10 w-6 -translate-x-1/2 cursor-ew-resize opacity-0"
            style={{ left: `${globalSplitPct}%` }}
          />
          <div className="pointer-events-none absolute left-3 top-14 z-10 border border-rule bg-surface px-2 py-0.5 font-mono text-[11px] tabular-nums text-inkMuted">
            {swipeBanner.left}
          </div>
          <div className="pointer-events-none absolute right-3 top-14 z-10 border border-rule bg-surface px-2 py-0.5 font-mono text-[11px] tabular-nums text-ink">
            {swipeBanner.right}
          </div>
        </>
      )}

      {webglError && (
        <div className="absolute inset-0 z-30 flex items-center justify-center bg-canvas p-6">
          <div className="max-w-md border border-rule bg-surface p-5">
            <div className="mb-1.5 flex items-center gap-2 text-xs font-medium text-warn">
              <span className="h-1.5 w-1.5 rounded-full bg-warn" />
              Orbital viewport unavailable
            </div>
            <p className="mb-4 text-xs leading-relaxed text-inkMuted">{webglError}</p>
            <div className="grid grid-cols-3 gap-3 border-t border-rule pt-3 font-mono text-[11px] tabular-nums">
              <div>
                <div className="text-[11px] text-inkDim">Satellites</div>
                <div className="text-ink">{compiledSats.length}</div>
              </div>
              <div>
                <div className="text-[11px] text-inkDim">ROIs</div>
                <div className="text-ink">{rois.length}</div>
              </div>
              <div>
                <div className="text-[11px] text-inkDim">UTC</div>
                <div className="text-ink">{formatUtcClock(hudClockMs).slice(11, 19)}</div>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Matte bottom-right hover readout (clears top toolbar & Data attribution) */}
      {hoverReadout && !webglError && (
        <div className="pointer-events-none absolute bottom-12 right-3 z-20 flex max-w-[340px] items-center gap-2 border border-rule bg-surface px-2.5 py-1.5">
          <span
            className="h-1.5 w-1.5 shrink-0 rounded-full"
            style={{ backgroundColor: hoverReadout.accent }}
          />
          <div className="min-w-0 leading-tight">
            <div className="truncate text-[12px] font-medium text-ink">{hoverReadout.title}</div>
            <div className="truncate font-mono text-[11px] text-inkMuted">
              {hoverReadout.kind} · {hoverReadout.subtitle}
            </div>
          </div>
        </div>
      )}

      {/* Vision Detection Detail Popover */}
      {activeVisionTooltip && (
        <div className="absolute right-3 top-14 z-30 w-72 border border-rule bg-surface p-3 text-xs text-ink">
          <div className="mb-1.5 flex items-start justify-between gap-2">
            <div className="flex items-center gap-1.5 font-mono text-[11px] text-inkMuted">
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  activeVisionTooltip.ais_status === "dark_candidate" ? "bg-crit" : "bg-accent"
                }`}
              />
              <span>{activeVisionTooltip.detector_type.replaceAll("_", " ")}</span>
            </div>
            <button
              type="button"
              onClick={() => setActiveVisionTooltip(null)}
              className="font-mono text-[11px] text-inkDim hover:text-ink"
            >
              Close
            </button>
          </div>
          <div className="mb-2 text-[13px] font-medium text-ink">
            {activeVisionTooltip.ais_status === "dark_candidate"
              ? "Dark vessel candidate"
              : activeVisionTooltip.ais_status === "unmatched_no_ais_coverage"
                ? "Vessel (no AIS coverage)"
                : activeVisionTooltip.ais_status === "ais_matched"
                  ? "Vessel (AIS matched)"
                  : activeVisionTooltip.sensor_source}
          </div>
          <div className="divide-y divide-ruleSubtle border-t border-rule font-mono text-[11px] tabular-nums text-inkMuted">
            <div className="flex justify-between gap-2 py-1">
              <span>Sensor(s)</span>
              <span className="text-ink">{activeVisionTooltip.sensors.join(", ")}</span>
            </div>
            <div className="flex justify-between gap-2 py-1">
              <span>Metric</span>
              <span className="text-ink">
                {activeVisionTooltip.metric_value} {activeVisionTooltip.metric_unit}
              </span>
            </div>
            <div className="flex justify-between gap-2 py-1">
              <span>z-score</span>
              <span className="text-ink">
                {activeVisionTooltip.z_score !== null ? activeVisionTooltip.z_score.toFixed(2) : "—"}
              </span>
            </div>
            <div className="flex justify-between gap-2 py-1">
              <span>Corroborated</span>
              <span className={activeVisionTooltip.corroborated ? "text-ok" : "text-warn"}>
                {activeVisionTooltip.corroborated ? "true" : "false"}
              </span>
            </div>
            <div className="flex justify-between gap-2 py-1">
              <span>H3 r7</span>
              <span className="text-ink">{activeVisionTooltip.h3_r7}</span>
            </div>
            <div className="flex justify-between gap-2 py-1">
              <span>SHA-256</span>
              <span className="truncate text-ink" title={activeVisionTooltip.evidence_sha256}>
                {activeVisionTooltip.evidence_sha256.slice(0, 12)}…
              </span>
            </div>
            <div className="flex justify-between gap-2 py-1">
              <span>T_v</span>
              <span className="text-ink">{activeVisionTooltip.valid_from.replace("T", " ").slice(0, 19)}Z</span>
            </div>
            <div className="flex justify-between gap-2 py-1">
              <span>T_k</span>
              <span className="text-ink">{activeVisionTooltip.ingested_at.replace("T", " ").slice(0, 19)}Z</span>
            </div>
          </div>
          {activeVisionTooltip.linked_edge_hint && onOpenCausalGraph && (
            <button
              type="button"
              onClick={onOpenCausalGraph}
              className="mt-2 w-full border border-rule bg-elevated px-2 py-1 text-left font-mono text-[11px] text-accent transition-colors hover:border-inkDim hover:text-ink"
            >
              Causal edge: {activeVisionTooltip.linked_edge_hint} →
            </button>
          )}
        </div>
      )}

      {/* Compact live layer marker popover */}
      {activeLayerTooltip && (
        <div className="absolute right-3 top-14 z-30 w-64 border border-rule bg-surface p-3 text-xs text-ink">
          <div className="mb-1.5 flex items-start justify-between gap-2">
            <div className="flex items-center gap-1.5 text-[11px] text-inkMuted">
              <span
                className="h-1.5 w-1.5 rounded-full"
                style={{ backgroundColor: activeLayerTooltip.color }}
              />
              <span>{activeLayerTooltip.layerLabel}</span>
            </div>
            <button
              type="button"
              onClick={() => setActiveLayerTooltip(null)}
              className="font-mono text-[11px] text-inkDim hover:text-ink"
              aria-label="Close marker details"
            >
              Close
            </button>
          </div>
          <div className="mb-2 text-[13px] font-medium text-ink">
            {activeLayerTooltip.item.label}
          </div>
          <div className="divide-y divide-ruleSubtle border-t border-rule font-mono text-[11px] tabular-nums text-inkMuted">
            <div className="flex justify-between py-1">
              <span>Position</span>
              <span className="text-ink">
                {formatCoord(activeLayerTooltip.item.lat, "N", "S")},{" "}
                {formatCoord(activeLayerTooltip.item.lon, "E", "W")}
              </span>
            </div>
            <div className="flex justify-between py-1">
              <span>Severity</span>
              <span style={{ color: activeLayerTooltip.color }}>
                {Number(activeLayerTooltip.item.severity ?? 0).toFixed(2)}
              </span>
            </div>
            <div className="flex justify-between py-1">
              <span>Captured</span>
              <span className="text-ink">
                {activeLayerTooltip.item.timestamp_utc.replace("T", " ").slice(0, 19)}Z
              </span>
            </div>
            {Object.entries(activeLayerTooltip.item.meta ?? {})
              .filter(([, v]) => v !== null && v !== undefined && String(v).length > 0)
              .slice(0, 4)
              .map(([k, v]) => (
                <div key={k} className="flex justify-between gap-2 py-1">
                  <span className="truncate text-inkDim">{k}</span>
                  <span className="truncate text-ink">{String(v)}</span>
                </div>
              ))}
          </div>
        </div>
      )}

      {/* Minimal sensor legend (bottom-right above telemetry strip, hidden when hovering or drawer open) */}
      {!webglError && !hoverReadout && !selectedRoiId && !selectedNoradId && (
        <div className="pointer-events-none absolute bottom-12 right-3 z-20 hidden items-center gap-3 border border-rule bg-surface px-2.5 py-1 text-[11px] text-inkMuted 2xl:flex">
          {(Object.entries(SENSOR_COLORS) as Array<[TleRecord["sensor_class"], string]>).map(
            ([sensorClass, hex]) => (
              <span key={sensorClass} className="flex items-center gap-1.5 whitespace-nowrap">
                <span className="h-[5px] w-[5px] rounded-full" style={{ backgroundColor: hex }} />
                <span>{sensorClass.replace("_", " ")}</span>
              </span>
            ),
          )}
        </div>
      )}

      {/* Single bottom-left telemetry strip (clean 8px gap below Data attribution at bottom: 48px) */}
      <div className="absolute bottom-3 left-3 z-20 flex min-h-[28px] max-w-[calc(100%-24px)] flex-nowrap items-center gap-x-2.5 overflow-hidden whitespace-nowrap border border-rule bg-surface px-2.5 py-1 font-mono text-[11px] tabular-nums text-inkMuted">
        <span className="pointer-events-none flex shrink-0 items-center gap-1.5">
          <span className={`h-[5px] w-[5px] rounded-full ${simTimeIso ? "bg-warn" : "bg-ok"}`} />
          <span className={simTimeIso ? "text-warn" : "text-ok"}>
            {simTimeIso ? "Replay" : "Live"}
          </span>
          <span className="text-ink">{formatUtcClock(hudClockMs).slice(11, 19)}Z</span>
        </span>
        <span className="h-3 w-px shrink-0 bg-rule" />
        <span className="pointer-events-none flex shrink-0 items-center gap-1.5">
          <span className="neton-tel-coords shrink-0 text-ink">
            {formatCoord(cameraReadout.lat, "N", "S")} {formatCoord(cameraReadout.lon, "E", "W")}
          </span>
          <span className="shrink-0 text-ink">{formatAltKm(cameraReadout.altMeters)}</span>
          <span className="neton-tel-mpp shrink-0 text-inkDim">{mppLabel}</span>
        </span>
        <span className="neton-tel-source flex shrink-0 items-center gap-1.5">
          <span className="text-inkDim">·</span>
          <span
            className={
              effectiveSourceBadge.startsWith("Esri · static ≤1m") && !changeOverlay
                ? "text-inkMuted"
                : "text-accent"
            }
          >
            {effectiveSourceBadge}
          </span>
        </span>
        {r2FadeNotice && (
          <>
            <span className="h-3 w-px shrink-0 bg-rule" />
            <span className="pointer-events-none shrink-0 text-warn">{r2FadeNotice}</span>
          </>
        )}
        {zoomRangePill && (
          <>
            <span className="h-3 w-px shrink-0 bg-rule" />
            <span className="pointer-events-none shrink-0 text-warn">{zoomRangePill}</span>
          </>
        )}
        {(tileStats.loading > 0 || tileStats.ok > 0 || tileStats.err > 0) && (
          <span className="neton-tel-tiles pointer-events-none flex shrink-0 items-center gap-1.5">
            <span className="h-3 w-px shrink-0 bg-rule" />
            {tileStats.loading > 0 ? (
              <span className="text-accent">Load {tileStats.loading}</span>
            ) : (
              <span className="text-inkDim">Tiles</span>
            )}
            <span>{tileStats.ok} ok</span>
            <span className={tileStats.err > 0 ? "text-crit" : "text-inkDim"}>
              {tileStats.err} err
            </span>
            {tileStats.avgMs > 0 && (
              <span className="hidden text-inkDim 2xl:inline">{tileStats.avgMs} ms</span>
            )}
          </span>
        )}
        {cursorTelemetry && !webglError && (
          <span className="neton-tel-cursor pointer-events-none flex min-w-0 shrink items-center gap-1.5 overflow-hidden">
            <span className="h-3 w-px shrink-0 bg-rule" />
            <span className={cursorTelemetry.isDay ? "shrink-0 text-warn" : "shrink-0 text-accent"}>
              {cursorTelemetry.isDay ? "DAY" : "NIGHT"} {cursorTelemetry.solarTime}
            </span>
            {cursorTelemetry.nearestName && cursorTelemetry.nearestKm !== null && (
              <span className="min-w-0 truncate text-inkMuted">
                Near <span className="text-ink">{cursorTelemetry.nearestName}</span>{" "}
                <span className="text-inkDim">{cursorTelemetry.nearestKm} km</span>
              </span>
            )}
          </span>
        )}
        {(measureMode || measureHasPoints) && (
          <>
            <span className="h-3 w-px shrink-0 bg-rule" />
            <span className="flex shrink-0 items-center gap-2">
              <span className="text-ink">
                {measureLabel ? `Dist ${measureLabel}` : "Click 2 pts"}
              </span>
              {measureHasPoints && (
                <button
                  type="button"
                  onClick={clearMeasurement}
                  className="text-inkDim hover:text-ink"
                >
                  Clear
                </button>
              )}
              {measureMode && onExitMeasure && (
                <button
                  type="button"
                  onClick={() => {
                    clearMeasurement();
                    onExitMeasure();
                  }}
                  className="text-inkDim hover:text-ink"
                >
                  Exit
                </button>
              )}
            </span>
          </>
        )}
        {activeLayerCount > 0 && (
          <>
            <span className="hidden h-3 w-px shrink-0 bg-rule 2xl:inline-block" />
            <span className="pointer-events-none hidden shrink-0 2xl:inline">
              <span className="text-inkDim">Events </span>
              <span className="text-ink">{activeLayerCount}</span>
            </span>
          </>
        )}
      </div>
    </div>
  );
}

export default OrbitalGlobe;
