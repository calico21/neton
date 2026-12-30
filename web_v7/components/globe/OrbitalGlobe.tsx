"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import type * as CesiumTypes from "cesium";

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
import type {
  GraphCausalPayload,
  LayerItem,
  LiveLayersPayload,
  PassesPayload,
  RoiDefinition,
  SurpriseEventsPayload,
  TleRecord,
} from "@/lib/types";
import type { WhatIfResult } from "@/lib/whatif_math";
import {
  buildGreatCircleArc,
  compileSatRecs,
  computeOrbitTracks,
  EDGE_CHANNEL_COLORS,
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

export interface OrbitalGlobeProps {
  rois: RoiDefinition[];
  tles: TleRecord[];
  passes: PassesPayload | null;
  surprise: SurpriseEventsPayload | null;
  graph: GraphCausalPayload | null;
  layers: LiveLayersPayload | null;
  enabledLayers: Record<string, boolean>;
  roiColorMode: "surprise" | "countdown";
  selectedRoiId: string | null;
  selectedNoradId: number | null;
  whatIfResult: WhatIfResult | null;
  simTimeIso?: string | null;
  focusTarget?: { lat: number; lon: number; altMeters?: number; nonce: number } | null;
  onSelectRoi: (roiId: string) => void;
  onSelectSatellite: (noradId: number) => void;
}

interface ActiveLayerTooltip {
  layerId: string;
  layerLabel: string;
  color: string;
  item: LayerItem;
}

interface HoverReadout {
  kind: "SAT" | "ROI" | "LAYER";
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

const DEFAULT_CAMERA = { lon: 28, lat: 24, altMeters: 16_500_000 };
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
  let inner = `<circle cx="10" cy="10" r="6" fill="${color}" fill-opacity="0.88" stroke="#090C10" stroke-width="1.8"/>`;
  if (shape === "diamond") {
    inner = `<polygon points="10,2 18,10 10,18 2,10" fill="${color}" fill-opacity="0.88" stroke="#090C10" stroke-width="1.8"/>`;
  } else if (shape === "triangle") {
    inner = `<polygon points="10,2 18,17 2,17" fill="${color}" fill-opacity="0.88" stroke="#090C10" stroke-width="1.6"/>`;
  } else if (shape === "square") {
    inner = `<rect x="4" y="4" width="12" height="12" rx="1.5" fill="${color}" fill-opacity="0.9" stroke="#090C10" stroke-width="1.8"/>`;
  }
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 20 20">${inner}</svg>`;
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

export function OrbitalGlobe({
  rois,
  tles,
  passes,
  surprise,
  graph,
  layers,
  enabledLayers,
  roiColorMode,
  selectedRoiId,
  selectedNoradId,
  whatIfResult,
  simTimeIso,
  focusTarget,
  onSelectRoi,
  onSelectSatellite,
}: OrbitalGlobeProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const cesiumRef = useRef<typeof CesiumTypes | null>(null);
  const viewerRef = useRef<CesiumTypes.Viewer | null>(null);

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

  // Callback refs so Cesium event handlers always invoke latest props without re-binding.
  const onSelectRoiRef = useRef(onSelectRoi);
  const onSelectSatRef = useRef(onSelectSatellite);
  onSelectRoiRef.current = onSelectRoi;
  onSelectSatRef.current = onSelectSatellite;

  const [viewerReadyTick, setViewerReadyTick] = useState(0);
  const [webglError, setWebglError] = useState<string | null>(null);
  const [hudClockMs, setHudClockMs] = useState<number>(() => parseSimBaseMs(simTimeIso));
  const [cameraReadout, setCameraReadout] = useState<CameraReadout>(DEFAULT_CAMERA);
  const [hoverReadout, setHoverReadout] = useState<HoverReadout | null>(null);
  const [activeLayerTooltip, setActiveLayerTooltip] = useState<ActiveLayerTooltip | null>(null);

  const compiledSats = useMemo(() => compileSatRecs(tles), [tles]);
  const compiledSatsRef = useRef<SatRecEntry[]>(compiledSats);
  compiledSatsRef.current = compiledSats;

  const selectedNoradRef = useRef<number | null>(selectedNoradId);
  selectedNoradRef.current = selectedNoradId;

  const enabledLayersRef = useRef(enabledLayers);
  enabledLayersRef.current = enabledLayers;

  const getMarkerIcon = (color: string, shape: "circle" | "diamond" | "triangle" | "square") => {
    const key = `${shape}:${color}`;
    const existing = markerCacheRef.current.get(key);
    if (existing) return existing;
    const url = buildMarkerDataUrl(color, shape);
    markerCacheRef.current.set(key, url);
    return url;
  };

  // Sync simulation clock anchor whenever simTimeIso changes.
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
    // Force immediate orbit track recompute on time-travel jump.
    lastOrbitRefreshRef.current = { simMs: 0, perfMs: 0 };
  }, [simTimeIso]);

  // 1-second HUD clock tick (only updates React state once per second).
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

  // Initialize Cesium Viewer once (zero SSR access, zero paid Ion token).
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
            "WebGL context unavailable in this environment (headless/software GPU disabled). Orbital state remains active below.",
          );
        }
        return;
      }

      // Required BEFORE importing/instantiating Cesium Viewer so workers & assets resolve under /cesium.
      (window as unknown as { CESIUM_BASE_URL?: string }).CESIUM_BASE_URL = "/cesium";

      try {
        const Cesium = await loadCesiumGlobal();
        if (disposed || !containerRef.current) return;

        Cesium.Ion.defaultAccessToken = "";

        const darkImagery = new Cesium.ImageryLayer(
          new Cesium.UrlTemplateImageryProvider({
            url: "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
            maximumLevel: 16,
            credit: "Esri Dark Gray Canvas / HERE / Garmin / OSM",
          }),
          {
            brightness: 1.28,
            contrast: 1.18,
            saturation: 0.9,
          },
        );

        viewer = new Cesium.Viewer(containerRef.current, {
          baseLayer: darkImagery,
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
          contextOptions: {
            webgl: {
              antialias: true,
              alpha: false,
              powerPreference: "high-performance",
            },
          },
        });

        // Subtle crisp coastline/border/city reference overlay
        viewer.imageryLayers.addImageryProvider(
          new Cesium.UrlTemplateImageryProvider({
            url: "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}",
            maximumLevel: 16,
            credit: "Esri Reference",
          }),
        );

        const scene = viewer.scene;
        scene.backgroundColor = Cesium.Color.fromCssColorString("#090C10");
        scene.globe.baseColor = Cesium.Color.fromCssColorString("#0B1018");
        scene.globe.enableLighting = false;
        scene.globe.showGroundAtmosphere = true;
        scene.globe.dynamicAtmosphereLighting = true;
        scene.globe.dynamicAtmosphereLightingFromSun = true;
        scene.globe.atmosphereLightIntensity = 12.0;
        scene.globe.depthTestAgainstTerrain = false;
        scene.fog.enabled = true;
        scene.fog.density = 0.00012;
        if (scene.skyAtmosphere) {
          scene.skyAtmosphere.saturationShift = -0.3;
          scene.skyAtmosphere.brightnessShift = -0.18;
        }
        scene.screenSpaceCameraController.minimumZoomDistance = 120_000;
        scene.screenSpaceCameraController.maximumZoomDistance = 42_000_000;

        // Sync solar terminator to initial UTC / Time-Travel timestamp.
        const initialAnchor = simClockAnchorRef.current;
        initialAnchor.perfMs = performance.now();
        viewer.clock.currentTime = Cesium.JulianDate.fromDate(new Date(initialAnchor.simMs));

        // Subtle initial orbital vantage showing Europe / MENA / Indian Ocean / East Asia corridor.
        viewer.camera.setView({
          destination: Cesium.Cartesian3.fromDegrees(
            DEFAULT_CAMERA.lon,
            DEFAULT_CAMERA.lat,
            DEFAULT_CAMERA.altMeters,
          ),
        });

        // Create dedicated CustomDataSource layers for isolated updates without destroying the viewer.
        const arcDs = new Cesium.CustomDataSource("neton-arcs");
        const roiDs = new Cesium.CustomDataSource("neton-rois");
        const whatIfDs = new Cesium.CustomDataSource("neton-whatif");
        const layerDs = new Cesium.CustomDataSource("neton-live-layers");
        const orbitDs = new Cesium.CustomDataSource("neton-orbits");
        const satDs = new Cesium.CustomDataSource("neton-satellites");

        await viewer.dataSources.add(arcDs);
        await viewer.dataSources.add(roiDs);
        await viewer.dataSources.add(whatIfDs);
        await viewer.dataSources.add(layerDs);
        await viewer.dataSources.add(orbitDs);
        await viewer.dataSources.add(satDs);

        if (disposed || viewer.isDestroyed()) {
          if (!viewer.isDestroyed()) viewer.destroy();
          return;
        }

        cesiumRef.current = Cesium;
        viewerRef.current = viewer;
        arcDsRef.current = arcDs;
        roiDsRef.current = roiDs;
        whatIfDsRef.current = whatIfDs;
        layerDsRef.current = layerDs;
        orbitDsRef.current = orbitDs;
        satDsRef.current = satDs;

        // Camera telemetry readout listener (throttled to ~4Hz).
        const onCameraChanged = () => {
          const now = performance.now();
          if (now - lastCamHudMs < 240 || !viewer || viewer.isDestroyed()) return;
          lastCamHudMs = now;
          const carto = viewer.camera.positionCartographic;
          if (!carto) return;
          setCameraReadout({
            lat: Cesium.Math.toDegrees(carto.latitude),
            lon: Cesium.Math.toDegrees(carto.longitude),
            altMeters: carto.height,
          });
        };
        viewer.camera.percentageChanged = 0.01;
        viewer.camera.changed.addEventListener(onCameraChanged);
        viewer.camera.moveEnd.addEventListener(onCameraChanged);
        removeCameraListener = () => {
          if (viewer && !viewer.isDestroyed()) {
            viewer.camera.changed.removeEventListener(onCameraChanged);
            viewer.camera.moveEnd.removeEventListener(onCameraChanged);
          }
        };

        // ScreenSpaceEventHandler for picking satellites, ROIs, and live layer markers.
        handler = new Cesium.ScreenSpaceEventHandler(scene.canvas);

        const resolveEntityId = (position: CesiumTypes.Cartesian2): string | null => {
          if (!viewer || viewer.isDestroyed()) return null;
          const picked = viewer.scene.pick(position);
          if (!picked || !picked.id) return null;
          const id = picked.id instanceof Cesium.Entity ? picked.id.id : null;
          return typeof id === "string" ? id : null;
        };

        handler.setInputAction((movement: CesiumTypes.ScreenSpaceEventHandler.PositionedEvent) => {
          const id = resolveEntityId(movement.position);
          if (!id) {
            setActiveLayerTooltip(null);
            return;
          }
          if (id.startsWith("sat:")) {
            const norad = Number.parseInt(id.slice(4), 10);
            if (Number.isFinite(norad)) {
              setActiveLayerTooltip(null);
              onSelectSatRef.current(norad);
            }
            return;
          }
          if (id.startsWith("sat_swath:")) {
            const norad = Number.parseInt(id.slice(10), 10);
            if (Number.isFinite(norad)) {
              setActiveLayerTooltip(null);
              onSelectSatRef.current(norad);
            }
            return;
          }
          if (id.startsWith("roi:") || id.startsWith("roi_hex:") || id.startsWith("whatif:")) {
            const colon = id.indexOf(":");
            const roiId = id.slice(colon + 1);
            if (roiId) {
              setActiveLayerTooltip(null);
              onSelectRoiRef.current(roiId);
            }
            return;
          }
          if (id.startsWith("layer:")) {
            const info = layerItemsLookupRef.current.get(id);
            setActiveLayerTooltip(info ?? null);
            return;
          }
          setActiveLayerTooltip(null);
        }, Cesium.ScreenSpaceEventType.LEFT_CLICK);

        let lastHoverMs = 0;
        let lastHoverId: string | null = null;
        handler.setInputAction((movement: CesiumTypes.ScreenSpaceEventHandler.MotionEvent) => {
          const now = performance.now();
          if (now - lastHoverMs < 70 || !viewer || viewer.isDestroyed()) return;
          lastHoverMs = now;
          const id = resolveEntityId(movement.endPosition);
          if (id === lastHoverId) return;
          lastHoverId = id;

          const canvas = viewer.scene.canvas;
          if (!id) {
            canvas.style.cursor = "grab";
            setHoverReadout(null);
            return;
          }

          const lookupKey = id.startsWith("roi_hex:")
            ? `roi:${id.slice(8)}`
            : id.startsWith("whatif:")
              ? `roi:${id.slice(7)}`
              : id.startsWith("sat_swath:")
                ? `sat:${id.slice(10)}`
                : id;
          const info = hoverLookupRef.current.get(lookupKey) ?? null;
          if (info) {
            canvas.style.cursor = "pointer";
            setHoverReadout(info);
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
      satDsRef.current = null;
      orbitDsRef.current = null;
      roiDsRef.current = null;
      whatIfDsRef.current = null;
      arcDsRef.current = null;
      layerDsRef.current = null;
      satStates.clear();
    };
  }, []);

  // Build & continuously propagate real-time satellites + nadir swaths + orbit tracks.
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
                width: isSelected ? 2.4 : 1.35,
                material: baseColor.withAlpha(isSelected ? 0.85 : 0.42),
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
                width: isSelected ? 2.0 : 1.15,
                material: new Cesium.PolylineDashMaterialProperty({
                  color: baseColor.withAlpha(isSelected ? 0.72 : 0.30),
                  dashLength: 14,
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

    // Remove stale sat hover entries.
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
          kind: "SAT",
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

        // Satellite marker + monospace callsign label.
        satDs.entities.add({
          id: `sat:${entry.record.norad_id}`,
          position: satPosProp,
          point: {
            pixelSize: isSelected ? 10 : 6.5,
            color: baseColor,
            outlineColor: isSelected
              ? Cesium.Color.WHITE
              : Cesium.Color.fromCssColorString("#090C10"),
            outlineWidth: isSelected ? 2.2 : 1.5,
          },
          label: {
            text: entry.shortLabel,
            font: isSelected
              ? "700 11px ui-monospace, SFMono-Regular, Menlo, monospace"
              : "600 10px ui-monospace, SFMono-Regular, Menlo, monospace",
            fillColor: isSelected ? Cesium.Color.WHITE : baseColor.withAlpha(0.92),
            outlineColor: Cesium.Color.fromCssColorString("#090C10"),
            outlineWidth: 3,
            style: Cesium.LabelStyle.FILL_AND_OUTLINE,
            pixelOffset: new Cesium.Cartesian2(10, -8),
            horizontalOrigin: Cesium.HorizontalOrigin.LEFT,
            verticalOrigin: Cesium.VerticalOrigin.CENTER,
            distanceDisplayCondition: new Cesium.DistanceDisplayCondition(0, isSelected ? 45_000_000 : 32_000_000),
          },
        });

        // Subtle nadir ground swath ellipse + hairline ring.
        const showSwath = enabledLayersRef.current.swaths !== false;
        if (showSwath) {
          satDs.entities.add({
            id: `sat_swath:${entry.record.norad_id}`,
            position: groundPosProp,
            ellipse: {
              semiMajorAxis: entry.swathRadiusMeters,
              semiMinorAxis: entry.swathRadiusMeters,
              height: 400,
              material: baseColor.withAlpha(isSelected ? 0.14 : 0.065),
              outline: true,
              outlineColor: baseColor.withAlpha(isSelected ? 0.72 : 0.34),
              outlineWidth: isSelected ? 1.5 : 1.0,
            },
          });

          // Crisp vertical nadir drop tether linking orbital body to ground swath center.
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
              width: isSelected ? 1.2 : 0.75,
              material: baseColor.withAlpha(isSelected ? 0.55 : 0.22),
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

      // Update solar terminator continuously with live/sim UTC time.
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
          // Time-travel jump or frozen clock: snap cleanly without artificial streaking.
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
    };

    const timer = window.setInterval(tick, SAT_TICK_MS);
    return () => window.clearInterval(timer);
    // Re-run only when constellation, viewer readiness, selection, simTimeIso, or orbit/swath toggles change.
  }, [
    compiledSats,
    viewerReadyTick,
    selectedNoradId,
    simTimeIso,
    enabledLayers.orbits,
    enabledLayers.swaths,
  ]);

  // Render 35 ROIs & Uber H3 r5 hex boundaries.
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
        const baseColor = Cesium.Color.fromCssColorString(hex);

        hoverLookupRef.current.set(`roi:${roi.roi_id}`, {
          kind: "ROI",
          title: roi.name,
          subtitle: `${roi.category.toUpperCase()} · ${statusLabel}`,
          accent: hex,
        });

        if (showH3) {
          const flatRing = normalizePolygonRing(roi.h3_r5_boundary);
          if (flatRing.length >= 6) {
            roiDs.entities.add({
              id: `roi_hex:${roi.roi_id}`,
              polygon: {
                hierarchy: new Cesium.PolygonHierarchy(
                  Cesium.Cartesian3.fromDegreesArray(flatRing),
                ),
                height: 1200,
                material: baseColor.withAlpha(isSelected ? 0.34 : 0.16),
                outline: true,
                outlineColor: isSelected
                  ? Cesium.Color.WHITE
                  : baseColor.withAlpha(0.76),
                outlineWidth: isSelected ? 2.2 : 1.1,
              },
            });
          }
        }

        const isHighPriority =
          isSelected || (roiColorMode === "surprise" && (evt?.max_abs_surprise ?? 0) >= 2.0);

        roiDs.entities.add({
          id: `roi:${roi.roi_id}`,
          position: Cesium.Cartesian3.fromDegrees(roi.lon, roi.lat, 2000),
          point: {
            pixelSize: isSelected ? 9.5 : isHighPriority ? 7 : 5.5,
            color: baseColor,
            outlineColor: isSelected
              ? Cesium.Color.WHITE
              : Cesium.Color.fromCssColorString("#090C10"),
            outlineWidth: isSelected ? 2.2 : 1.4,
          },
          label: {
            text: isSelected ? `${roi.name.toUpperCase()} [${statusLabel}]` : roi.name,
            font: isSelected
              ? "700 10.5px ui-monospace, SFMono-Regular, Menlo, monospace"
              : "500 9.5px ui-monospace, SFMono-Regular, Menlo, monospace",
            fillColor: isSelected
              ? Cesium.Color.WHITE
              : Cesium.Color.fromCssColorString("#CBD5E1"),
            outlineColor: Cesium.Color.fromCssColorString("#090C10"),
            outlineWidth: 3,
            style: Cesium.LabelStyle.FILL_AND_OUTLINE,
            pixelOffset: new Cesium.Cartesian2(0, -11),
            horizontalOrigin: Cesium.HorizontalOrigin.CENTER,
            verticalOrigin: Cesium.VerticalOrigin.BOTTOM,
            distanceDisplayCondition: new Cesium.DistanceDisplayCondition(
              0,
              isHighPriority ? 26_000_000 : 8_500_000,
            ),
          },
        });
      }
    } finally {
      roiDs.entities.resumeEvents();
    }
  }, [rois, passes, surprise, roiColorMode, selectedRoiId, enabledLayers.h3, simTimeIso, viewerReadyTick]);

  // Render pulsing What-If propagation shock rings.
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
      whatIfResult.topImpacted.forEach((impact, idx) => {
        const roi = impact.roiId ? roiById.get(impact.roiId) : undefined;
        const node = nodeById.get(impact.nodeId);
        const lat = roi?.lat ?? node?.lat ?? null;
        const lon = roi?.lon ?? node?.lon ?? null;
        if (lat === null || lon === null || !Number.isFinite(lat) || !Number.isFinite(lon)) {
          return;
        }

        const isDisruption = impact.deltaX < 0;
        const baseColor = Cesium.Color.fromCssColorString(isDisruption ? "#EF4444" : "#10B981");
        const norm = Math.min(1, Math.abs(impact.deltaX) / maxAbs);
        const baseRadiusM = 110_000 + norm * 380_000;
        const phaseOffset = idx * 0.45;
        const targetEntityId = impact.roiId ? `whatif:${impact.roiId}` : `whatif_node:${impact.nodeId}`;

        // Pulsing outer shock ring.
        const radiusProp = new Cesium.CallbackProperty(() => {
          const wave = 0.88 + 0.24 * Math.sin(performance.now() * 0.0038 - phaseOffset);
          return baseRadiusM * wave;
        }, false);

        whatIfDs.entities.add({
          id: targetEntityId,
          position: Cesium.Cartesian3.fromDegrees(lon, lat, 1800),
          ellipse: {
            semiMajorAxis: radiusProp,
            semiMinorAxis: radiusProp,
            height: 1800,
            material: baseColor.withAlpha(0.11 + norm * 0.14),
            outline: true,
            outlineColor: baseColor.withAlpha(0.88),
            outlineWidth: impact.nodeId === whatIfResult.shockNodeId ? 2.6 : 1.6,
          },
        });

        // Static inner anchor ring for shock epicenter clarity.
        if (impact.nodeId === whatIfResult.shockNodeId) {
          whatIfDs.entities.add({
            id: `whatif_epicenter:${impact.nodeId}`,
            position: Cesium.Cartesian3.fromDegrees(lon, lat, 2400),
            ellipse: {
              semiMajorAxis: baseRadiusM * 0.42,
              semiMinorAxis: baseRadiusM * 0.42,
              height: 2400,
              material: baseColor.withAlpha(0.24),
              outline: true,
              outlineColor: Cesium.Color.WHITE.withAlpha(0.9),
              outlineWidth: 2,
            },
          });
        }
      });
    } finally {
      whatIfDs.entities.resumeEvents();
    }
  }, [whatIfResult, rois, graph, viewerReadyTick]);

  // Render subtle great-circle supply-chain arcs from graph_causal.
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    const arcDs = arcDsRef.current;
    if (!Cesium || !viewer || !arcDs || viewer.isDestroyed()) return;

    arcDs.entities.removeAll();
    if (!enabledLayers.arcs || !graph) return;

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
            ? "#EF4444"
            : EDGE_CHANNEL_COLORS[edge.channel] ?? "#38BDF8";
        const color = Cesium.Color.fromCssColorString(rawColor);

        segments.forEach((seg, segIdx) => {
          const flat: number[] = [];
          for (const p of seg) flat.push(p.lon, p.lat, p.altMeters);
          arcDs.entities.add({
            id: `arc:${edge.edge_id}:${segIdx}`,
            polyline: {
              positions: Cesium.Cartesian3.fromDegreesArrayHeights(flat),
              width: isHighlighted ? 2.2 : Math.max(0.9, Math.min(1.8, Math.abs(edge.signed_weight) * 1.8)),
              material: new Cesium.PolylineGlowMaterialProperty({
                glowPower: isHighlighted ? 0.25 : 0.14,
                color: color.withAlpha(isHighlighted ? 0.78 : 0.28),
              }),
              arcType: Cesium.ArcType.NONE,
            },
          });
        });
      }
    } finally {
      arcDs.entities.resumeEvents();
    }
  }, [enabledLayers.arcs, graph, rois, whatIfResult, viewerReadyTick]);

  // Render switchable live intelligence layers (portwatch, adsb, asam, firms).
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
        if (!enabledLayers[layerId]) continue;
        const snapshot = layers.layers[layerId];
        if (!snapshot || !snapshot.items?.length) continue;

        const style = LAYER_STYLE[layerId] ?? {
          color: "#38BDF8",
          label: layerId.toUpperCase(),
          pixelSize: 5,
          shape: "circle" as const,
        };
        const iconUrl = getMarkerIcon(style.color, style.shape);

        for (const item of snapshot.items) {
          if (!Number.isFinite(item.lat) || !Number.isFinite(item.lon)) continue;
          const entityId = `layer:${layerId}:${item.item_id}`;
          const scale = Math.max(0.7, Math.min(1.45, 0.8 + (item.severity ?? 0.5) * 0.45));

          layerItemsLookupRef.current.set(entityId, {
            layerId,
            layerLabel: snapshot.label || style.label,
            color: style.color,
            item,
          });
          hoverLookupRef.current.set(entityId, {
            kind: "LAYER",
            title: item.label,
            subtitle: `${style.label} · SEV ${Number(item.severity ?? 0).toFixed(2)}`,
            accent: style.color,
          });

          layerDs.entities.add({
            id: entityId,
            position: Cesium.Cartesian3.fromDegrees(item.lon, item.lat, 2500),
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
  }, [
    layers,
    enabledLayers,
    viewerReadyTick,
  ]);

  // Smooth camera.flyTo when focusTarget prop updates (gated by nonce so user controls stay free).
  useEffect(() => {
    const Cesium = cesiumRef.current;
    const viewer = viewerRef.current;
    if (!Cesium || !viewer || !focusTarget || viewer.isDestroyed()) return;
    if (lastFocusNonceRef.current === focusTarget.nonce) return;
    lastFocusNonceRef.current = focusTarget.nonce;

    viewer.camera.flyTo({
      destination: Cesium.Cartesian3.fromDegrees(
        focusTarget.lon,
        focusTarget.lat,
        focusTarget.altMeters ?? 2_800_000,
      ),
      duration: 1.25,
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

  return (
    <div className="relative h-full w-full overflow-hidden bg-[#090C10] select-none">
      {/* Cesium 3D WebGL Canvas Container */}
      <div ref={containerRef} className="absolute inset-0 h-full w-full" />

      {/* Subtle vignette framing so the orbital globe blends into obsidian panels */}
      <div
        className="pointer-events-none absolute inset-0"
        style={{
          background:
            "radial-gradient(circle at center, rgba(9,12,16,0) 62%, rgba(9,12,16,0.68) 100%)",
        }}
      />

      {/* Graceful WebGL diagnostic fallback (headless / no-GPU safety) */}
      {webglError && (
        <div className="absolute inset-0 z-30 flex items-center justify-center bg-[#090C10] p-6">
          <div className="max-w-md border border-[#212A36] bg-[#0F141B] p-5 font-mono text-xs text-slate-300 shadow-2xl">
            <div className="mb-2 flex items-center gap-2 text-[#F59E0B]">
              <span className="h-2 w-2 rounded-full bg-[#F59E0B]" />
              <span className="font-semibold tracking-wider">ORBITAL VIEWPORT DEGRADED</span>
            </div>
            <p className="mb-3 leading-relaxed text-slate-400">{webglError}</p>
            <div className="grid grid-cols-3 gap-2 border-t border-[#212A36] pt-3 text-[11px]">
              <div>
                <div className="text-slate-500">SATELLITES</div>
                <div className="text-[#38BDF8]">{compiledSats.length}</div>
              </div>
              <div>
                <div className="text-slate-500">ROIS</div>
                <div className="text-[#10B981]">{rois.length}</div>
              </div>
              <div>
                <div className="text-slate-500">CLOCK</div>
                <div className="text-slate-200">{formatUtcClock(hudClockMs).slice(11, 19)}</div>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Subtle top-left hover readout chip */}
      {hoverReadout && !webglError && (
        <div className="pointer-events-none absolute left-3 top-3 z-20 flex items-center gap-2.5 border border-[#212A36] bg-[#090C10]/90 px-2.5 py-1.5 font-mono backdrop-blur-sm">
          <span
            className="h-2 w-2 shrink-0 rounded-full"
            style={{ backgroundColor: hoverReadout.accent }}
          />
          <div className="leading-tight">
            <div className="flex items-center gap-1.5 text-[11px] font-semibold text-slate-100">
              <span className="text-[9px] tracking-widest text-slate-500">{hoverReadout.kind}</span>
              <span>{hoverReadout.title}</span>
            </div>
            <div className="text-[10px] text-slate-400">{hoverReadout.subtitle}</div>
          </div>
        </div>
      )}

      {/* Sensor legend micro-strip (bottom-right, compact) */}
      {!webglError && (
        <div className="pointer-events-none absolute bottom-3 right-3 z-20 hidden items-center gap-2.5 border border-[#212A36] bg-[#090C10]/85 px-2.5 py-1 font-mono text-[9px] tracking-wider text-slate-400 backdrop-blur-sm md:flex">
          {(Object.entries(SENSOR_COLORS) as Array<[TleRecord["sensor_class"], string]>).map(
            ([sensorClass, hex]) => (
              <span key={sensorClass} className="flex items-center gap-1">
                <span className="h-1.5 w-1.5 rounded-full" style={{ backgroundColor: hex }} />
                {sensorClass.replace("_", " ")}
              </span>
            ),
          )}
        </div>
      )}

      {/* Click tooltip for live intelligence layer markers */}
      {activeLayerTooltip && (
        <div className="absolute right-3 top-3 z-30 w-64 border border-[#212A36] bg-[#090C10]/95 p-3 font-mono text-[11px] text-slate-200 shadow-2xl backdrop-blur-md">
          <div className="mb-1.5 flex items-start justify-between gap-2">
            <div className="flex items-center gap-1.5">
              <span
                className="h-2 w-2 rounded-full"
                style={{ backgroundColor: activeLayerTooltip.color }}
              />
              <span className="text-[10px] font-semibold tracking-widest text-slate-400">
                {activeLayerTooltip.layerLabel}
              </span>
            </div>
            <button
              type="button"
              onClick={() => setActiveLayerTooltip(null)}
              className="text-[10px] text-slate-500 transition-colors hover:text-slate-200"
              aria-label="Close marker details"
            >
              [X]
            </button>
          </div>
          <div className="mb-2 text-xs font-semibold text-slate-100">
            {activeLayerTooltip.item.label}
          </div>
          <div className="space-y-1 border-t border-[#212A36] pt-2 text-[10px] text-slate-400">
            <div className="flex justify-between">
              <span>POS</span>
              <span className="text-slate-200">
                {formatCoord(activeLayerTooltip.item.lat, "N", "S")},{" "}
                {formatCoord(activeLayerTooltip.item.lon, "E", "W")}
              </span>
            </div>
            <div className="flex justify-between">
              <span>SEVERITY</span>
              <span style={{ color: activeLayerTooltip.color }}>
                {Number(activeLayerTooltip.item.severity ?? 0).toFixed(2)}
              </span>
            </div>
            <div className="flex justify-between">
              <span>TIMESTAMP</span>
              <span className="text-slate-300">
                {activeLayerTooltip.item.timestamp_utc.replace("T", " ").slice(0, 19)}Z
              </span>
            </div>
            {Object.entries(activeLayerTooltip.item.meta ?? {})
              .filter(([, v]) => v !== null && v !== undefined && String(v).length > 0)
              .slice(0, 4)
              .map(([k, v]) => (
                <div key={k} className="flex justify-between gap-2">
                  <span className="truncate uppercase text-slate-500">{k}</span>
                  <span className="truncate text-slate-200">{String(v)}</span>
                </div>
              ))}
          </div>
        </div>
      )}

      {/* Compact Palantir mission-control HUD (bottom-left) */}
      <div className="pointer-events-none absolute bottom-3 left-3 z-20 flex flex-wrap items-center gap-x-3 gap-y-1 border border-[#212A36] bg-[#090C10]/90 px-3 py-1.5 font-mono text-[10px] tracking-wider text-slate-300 backdrop-blur-sm">
        <div className="flex items-center gap-1.5">
          <span
            className={`h-1.5 w-1.5 rounded-full ${
              simTimeIso ? "bg-[#F59E0B]" : "animate-pulse bg-[#10B981]"
            }`}
          />
          <span className={simTimeIso ? "font-semibold text-[#F59E0B]" : "font-semibold text-[#10B981]"}>
            {simTimeIso ? "SIM" : "LIVE"}
          </span>
          <span className="tabular-nums text-slate-100">{formatUtcClock(hudClockMs)}</span>
        </div>

        <span className="h-3 w-px bg-[#212A36]" />

        <div className="flex items-center gap-1">
          <span className="text-slate-500">SAT</span>
          <span className="tabular-nums text-[#38BDF8]">{compiledSats.length}</span>
        </div>

        <div className="flex items-center gap-1">
          <span className="text-slate-500">ROI</span>
          <span className="tabular-nums text-slate-100">{rois.length}</span>
          <span className="text-[9px] text-slate-500">
            [{roiColorMode === "surprise" ? "SURP" : "PASS"}]
          </span>
        </div>

        {activeLayerCount > 0 && (
          <div className="flex items-center gap-1">
            <span className="text-slate-500">LAYERS</span>
            <span className="tabular-nums text-[#F59E0B]">{activeLayerCount}</span>
          </div>
        )}

        <span className="hidden h-3 w-px bg-[#212A36] sm:inline-block" />

        <div className="hidden items-center gap-2 tabular-nums text-slate-400 sm:flex">
          <span>{formatCoord(cameraReadout.lat, "N", "S")}</span>
          <span>{formatCoord(cameraReadout.lon, "E", "W")}</span>
          <span className="text-slate-500">ALT</span>
          <span className="text-slate-200">{formatAltKm(cameraReadout.altMeters)}</span>
        </div>
      </div>
    </div>
  );
}

export default OrbitalGlobe;
