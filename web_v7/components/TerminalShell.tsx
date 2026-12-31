"use client";

import dynamic from "next/dynamic";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  PanelLeftClose,
  PanelLeftOpen,
  Radio,
  RefreshCw,
  Ruler,
  Search,
  Sun,
  Waves,
  Zap,
} from "lucide-react";
import {
  formatRelativeAge,
  formatUtcShort,
  loadGlobalAtlas,
  loadHazards,
  loadNetonBundle,
  loadRoiDetections,
  loadSubseaCables,
} from "@/lib/data_client";
import {
  ATLAS_CATEGORY_META,
  ATLAS_CATEGORY_ORDER,
  CORRIDOR_BOOKMARKS,
  type CorridorBookmark,
} from "@/lib/corridors";
import type {
  AtlasCategory,
  AtlasChannel,
  ChipArtifact,
  GlobalAtlasPayload,
  GlobeProjectionMode,
  HazardEvent,
  HazardRoiAlert,
  HazardsPayload,
  NetonBundle,
  OverpassEvent,
  RoiDetectionsPayload,
  SubseaCableFeature,
  SubseaCablesPayload,
  SurpriseEvent,
} from "@/lib/types";
import {
  simulateAtlasShock,
  simulateClientWhatIf,
  type AtlasShockResult,
  type WhatIfResult,
} from "@/lib/whatif_math";
import {
  compileSatRecs,
  computeNextPassesForRoi,
  haversineKm,
} from "@/components/globe/orbital_math";
import type { LayerPriority } from "@/components/globe/chip_mosaic";
import {
  getDefaultModeForSource,
  IMAGERY_SOURCE_MAP,
  IMAGERY_SOURCES,
  isModeSupportedBySource,
  SPECTRAL_MODE_MAP,
  SPECTRAL_MODES,
  type ImagerySource,
  type UnifiedSpectralMode,
} from "@/components/globe/gibs_layers";
import type { OrbitalGlobeFocusTarget } from "@/components/globe/OrbitalGlobe";
import { RoiDrawer } from "@/components/inspector/RoiDrawer";
import { AtlasRoiDrawer } from "@/components/inspector/AtlasRoiDrawer";
import { ShockSimPanel } from "@/components/inspector/ShockSimPanel";
import { SitrepDrawer } from "@/components/inspector/SitrepDrawer";
import { SatellitePanel } from "@/components/inspector/SatellitePanel";
import { CommandPalette } from "@/components/inspector/CommandPalette";
import { CausalGraphPanel } from "@/components/graph/CausalGraphPanel";
import { TimeTravelBar } from "@/components/timetravel/TimeTravelBar";
import { SensorHealthPanel } from "@/components/health/SensorHealthPanel";
import { MarketShadowTab } from "@/components/market/MarketShadowTab";

const OrbitalGlobe = dynamic(
  () => import("@/components/globe/OrbitalGlobe").then((m) => m.OrbitalGlobe),
  {
    ssr: false,
    loading: () => (
      <div className="flex h-full w-full items-center justify-center bg-canvas font-mono text-[11px] text-inkDim">
        Loading orbital engine…
      </div>
    ),
  },
);

type ActiveTab = "globe" | "graph" | "health" | "market";

const DEFAULT_LAYERS: Record<string, boolean> = {
  gibs: true,
  chips: true,
  h3: true,
  arcs: true,
  orbits: true,
  swaths: true,
  portwatch: true,
  ais: true,
  adsb: true,
  asam: true,
  firms: true,
  vision: true,
};

const LAYER_META: Array<{ key: string; label: string; dot: string }> = [
  { key: "vision", label: "AI Detections & Masks", dot: "#B85D56" },
  { key: "gibs", label: "Global rolling (GIBS)", dot: "#6C9BC2" },
  { key: "chips", label: "Satellite chips (R2)", dot: "#E6E9ED" },
  { key: "h3", label: "ROI boundaries", dot: "#6C9BC2" },
  { key: "arcs", label: "Supply arcs", dot: "#5B7E9D" },
  { key: "orbits", label: "Orbit tracks", dot: "#6B9E78" },
  { key: "portwatch", label: "PortWatch chokepoints", dot: "#6B9E78" },
  { key: "ais", label: "Digitraffic AIS", dot: "#679694" },
  { key: "adsb", label: "ADS-B aircraft", dot: "#B89352" },
  { key: "asam", label: "ASAM maritime alerts", dot: "#B85D56" },
  { key: "firms", label: "FIRMS thermal", dot: "#B57A57" },
];

type AutoRefreshMinutes = 0 | 15 | 30;
type WatchlistFilter = "all" | "pairs" | "clouded" | "alerts";

const RIGHT_DRAWER_WIDTH_PX = 480;
const GLOBAL_RESET_VIEW = { lat: 24, lon: 28, altMeters: 15_800_000 };

function computeAdaptiveRoiAltMeters(roi: {
  roi_id: string;
  name: string;
  category: string;
}): number {
  const id = roi.roi_id.toLowerCase();
  const name = roi.name.toLowerCase();
  if (
    id.includes("mine") ||
    id.includes("escondida") ||
    id.includes("atacama") ||
    name.includes("mine")
  ) {
    return 12_000;
  }
  if (
    [
      "roi_hormuz",
      "roi_suez",
      "roi_bab_el_mandeb",
      "roi_malacca",
      "roi_bosporus",
      "roi_gibraltar",
      "roi_taiwan_strait",
      "roi_baltic_estlink",
      "roi_panama",
    ].includes(id)
  ) {
    return 45_000;
  }
  if (
    roi.category === "semiconductor" ||
    roi.category === "energy_materials" ||
    id.includes("rotterdam") ||
    id.includes("lng") ||
    id.includes("port") ||
    id.includes("terminal")
  ) {
    return 3_500;
  }
  return 25_000;
}

export function TerminalShell() {
  const [bundle, setBundle] = useState<NetonBundle | null>(null);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState<ActiveTab>("globe");
  const [leftRailOpen, setLeftRailOpen] = useState(true);
  const [enabledLayers, setEnabledLayers] = useState<Record<string, boolean>>(DEFAULT_LAYERS);
  const [imagerySource, setImagerySource] = useState<ImagerySource>("auto");
  const [changeOverlay, setChangeOverlay] = useState<boolean>(false);
  const [spectralMode, setSpectralMode] = useState<UnifiedSpectralMode>("auto");
  const [layerPriority, setLayerPriority] = useState<LayerPriority>("detail");
  const [hiResEnabled, setHiResEnabled] = useState<boolean>(false);
  const [hideMpcClouds, setHideMpcClouds] = useState<boolean>(false);
  const [showAllChips, setShowAllChips] = useState<boolean>(false);
  const [paletteOpen, setPaletteOpen] = useState<boolean>(false);
  const camUrlRef = useRef<{ lat: number; lon: number; altMeters: number }>({
    lat: GLOBAL_RESET_VIEW.lat,
    lon: GLOBAL_RESET_VIEW.lon,
    altMeters: GLOBAL_RESET_VIEW.altMeters,
  });
  const urlInitAppliedRef = useRef<boolean>(false);
  const urlSyncTimerRef = useRef<number | null>(null);
  const [watchlistFilter, setWatchlistFilter] = useState<WatchlistFilter>("all");
  const [chipOpacity, setChipOpacity] = useState<number>(0.9);
  const [globalSwipe, setGlobalSwipe] = useState<boolean>(false);
  const [compareSource, setCompareSource] = useState<ImagerySource | null>("esri");
  const [measureMode, setMeasureMode] = useState<boolean>(false);
  const [autoRefreshMin, setAutoRefreshMin] = useState<AutoRefreshMinutes>(30);
  const [refreshNonce, setRefreshNonce] = useState<number>(0);
  const [gibsStatus, setGibsStatus] = useState<{
    effectiveDate: string | null;
    compareDate: string | null;
    layerId: string | null;
    loading: boolean;
    staticBaseActive: boolean;
    hiResInfo: string | null;
  }>({
    effectiveDate: null,
    compareDate: null,
    layerId: null,
    loading: false,
    staticBaseActive: false,
    hiResInfo: null,
  });
  const [mosaicStats, setMosaicStats] = useState<{ rendered: number; total: number }>({
    rendered: 0,
    total: 0,
  });
  const [roiColorMode, setRoiColorMode] = useState<"surprise" | "countdown">("surprise");
  const [selectedRoiId, setSelectedRoiId] = useState<string | null>(null);
  const [selectedNoradId, setSelectedNoradId] = useState<number | null>(null);
  const [detections, setDetections] = useState<RoiDetectionsPayload | null>(null);
  const [whatIfResult, setWhatIfResult] = useState<WhatIfResult | null>(null);
  const [focusTarget, setFocusTarget] = useState<OrbitalGlobeFocusTarget | null>(null);

  // Global Atlas (337 ROIs, 294 arcs), Subsea Cables, Hazards, Terminator, Shock Sim & Sitrep state
  const [atlas, setAtlas] = useState<GlobalAtlasPayload | null>(null);
  const [subsea, setSubsea] = useState<SubseaCablesPayload | null>(null);
  const [hazards, setHazards] = useState<HazardsPayload | null>(null);
  const [activeCategories, setActiveCategories] = useState<AtlasCategory[] | "all">("all");
  const [activeChannel, setActiveChannel] = useState<AtlasChannel | "all">("all");
  const [arcMode, setArcMode] = useState<"global" | "focused">("global");
  const [animateFlow, setAnimateFlow] = useState<boolean>(false);
  const [showSubsea, setShowSubsea] = useState<boolean>(false);
  const [showTerminator, setShowTerminator] = useState<boolean>(true);
  const [showHazards, setShowHazards] = useState<boolean>(true);
  const [projectionMode, setProjectionMode] = useState<GlobeProjectionMode>("3d");
  const [shockSimOpen, setShockSimOpen] = useState<boolean>(false);
  const [atlasShock, setAtlasShock] = useState<AtlasShockResult | null>(null);
  const [sitrepOpen, setSitrepOpen] = useState<boolean>(false);
  const [trackSatNoradId, setTrackSatNoradId] = useState<number | null>(null);

  // Dual-time state
  const [liveMode, setLiveMode] = useState(true);
  const [tVCutoff, setTVCutoff] = useState<string>("");
  const [tKCutoff, setTKCutoff] = useState<string>("");

  const scheduleUrlSync = useCallback(
    (override?: {
      roiId?: string | null;
      source?: ImagerySource;
      band?: UnifiedSpectralMode;
      hires?: boolean;
      live?: boolean;
      tv?: string;
    }) => {
      if (typeof window === "undefined") return;
      if (urlSyncTimerRef.current !== null) {
        window.clearTimeout(urlSyncTimerRef.current);
      }
      urlSyncTimerRef.current = window.setTimeout(() => {
        const sp = new URLSearchParams();
        const rId = override?.roiId !== undefined ? override.roiId : selectedRoiId;
        const src = override?.source ?? imagerySource;
        const b = override?.band ?? spectralMode;
        const hr = override?.hires ?? hiResEnabled;
        const isLive = override?.live ?? liveMode;
        const tvVal = override?.tv ?? tVCutoff;
        if (rId) sp.set("roi", rId);
        const c = camUrlRef.current;
        sp.set("lat", c.lat.toFixed(3));
        sp.set("lon", c.lon.toFixed(3));
        sp.set("alt", String(Math.round(c.altMeters)));
        if (src !== "auto") sp.set("source", src);
        sp.set("band", b);
        if (hr) sp.set("hires", "1");
        if (!isLive && tvVal) sp.set("tv", tvVal);
        const next = `${window.location.pathname}?${sp.toString()}`;
        if (next !== `${window.location.pathname}${window.location.search}`) {
          window.history.replaceState(null, "", next);
        }
      }, 600);
    },
    [selectedRoiId, imagerySource, spectralMode, hiResEnabled, liveMode, tVCutoff],
  );

  // Optional auto-refresh for global rolling GIBS layers in Live mode
  useEffect(() => {
    if (!liveMode || autoRefreshMin === 0) return;
    const id = window.setInterval(() => {
      setRefreshNonce((n) => n + 1);
    }, autoRefreshMin * 60_000);
    return () => window.clearInterval(id);
  }, [liveMode, autoRefreshMin]);

  const activeModeSpec = SPECTRAL_MODE_MAP[spectralMode];

  // Load bundle on mount + best-effort live proxy refresh
  useEffect(() => {
    let active = true;
    (async () => {
      const [data, atlasData, subseaData, hazardsData] = await Promise.all([
        loadNetonBundle(),
        loadGlobalAtlas(),
        loadSubseaCables(),
        loadHazards(null),
      ]);
      if (!active) return;
      setBundle(data);
      if (atlasData) setAtlas(atlasData);
      if (subseaData) setSubsea(subseaData);
      if (hazardsData) setHazards(hazardsData);
      const maxTv =
        data.surprise?.events
          .map((e) => e.acquired_at_utc)
          .sort()
          .at(-1) ||
        data.manifest?.generated_at_utc ||
        new Date().toISOString();
      const maxTk = data.manifest?.generated_at_utc || new Date().toISOString();
      setTVCutoff(maxTv);
      setTKCutoff(maxTk);
      setLoading(false);

      try {
        const [tlesRes, layersRes] = await Promise.allSettled([
          fetch("/api/live/tles"),
          fetch("/api/live/layers"),
        ]);
        if (!active) return;
        if (tlesRes.status === "fulfilled" && tlesRes.value.ok) {
          const liveTles = await tlesRes.value.json();
          if (Array.isArray(liveTles?.satellites) && liveTles.satellites.length > 0) {
            setBundle((prev) => (prev ? { ...prev, tles: liveTles } : prev));
          }
        }
        if (layersRes.status === "fulfilled" && layersRes.value.ok) {
          const liveLayers = await layersRes.value.json();
          if (liveLayers?.layers) {
            setBundle((prev) => (prev ? { ...prev, layers: liveLayers } : prev));
          }
        }
      } catch {
        // Keep bundle snapshot silently
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!selectedRoiId) {
      setDetections(null);
      return;
    }
    let active = true;
    loadRoiDetections(selectedRoiId).then((det) => {
      if (active) setDetections(det);
    });
    return () => {
      active = false;
    };
  }, [selectedRoiId]);

  // Keep USGS/EONET hazards strictly bitemporal (time <= T_v) during Replay
  useEffect(() => {
    if (loading) return;
    let active = true;
    const cutoff = liveMode ? null : tVCutoff || null;
    loadHazards(cutoff).then((h) => {
      if (active && h) setHazards(h);
    });
    return () => {
      active = false;
    };
  }, [loading, liveMode, tVCutoff]);

  const rois = useMemo(() => bundle?.rois?.rois ?? [], [bundle]);
  const tles = useMemo(() => bundle?.tles?.satellites ?? [], [bundle]);
  const events = useMemo(() => bundle?.surprise?.events ?? [], [bundle]);

  const tVMax = useMemo(
    () =>
      events
        .map((e) => e.acquired_at_utc)
        .sort()
        .at(-1) ||
      bundle?.manifest?.generated_at_utc ||
      "",
    [events, bundle],
  );
  const tKMax = useMemo(() => bundle?.manifest?.generated_at_utc || "", [bundle]);

  // Bitemporal resolution: select latest version with observed_published_at_utc <= tKCutoff
  // BEFORE dropping retractions and BEFORE filtering acquired_at_utc <= tVCutoff.
  const filteredSurpriseByRoi = useMemo(() => {
    const out: Record<string, SurpriseEvent> = {};
    if (!events.length) return out;
    const tkMs = liveMode ? Number.POSITIVE_INFINITY : new Date(tKCutoff).getTime();
    const tvMs = liveMode ? Number.POSITIVE_INFINITY : new Date(tVCutoff).getTime();

    const byEvent = new Map<string, SurpriseEvent>();
    for (const ev of events) {
      const pubMs = new Date(ev.observed_published_at_utc).getTime();
      if (pubMs <= tkMs) {
        const existing = byEvent.get(ev.event_id);
        if (
          !existing ||
          new Date(ev.observed_published_at_utc).getTime() >=
            new Date(existing.observed_published_at_utc).getTime()
        ) {
          byEvent.set(ev.event_id, ev);
        }
      }
    }
    const candidates = Array.from(byEvent.values())
      .filter((ev) => !ev.is_retracted)
      .filter((ev) => new Date(ev.acquired_at_utc).getTime() <= tvMs)
      .sort(
        (a, b) =>
          new Date(a.acquired_at_utc).getTime() - new Date(b.acquired_at_utc).getTime(),
      );
    for (const ev of candidates) {
      out[ev.roi_id] = ev;
    }
    return out;
  }, [events, liveMode, tKCutoff, tVCutoff]);

  const effectiveSurprise = useMemo(() => {
    if (!bundle?.surprise) return null;
    return {
      ...bundle.surprise,
      latest_by_roi: filteredSurpriseByRoi,
    };
  }, [bundle, filteredSurpriseByRoi]);

  const selectedRoi = useMemo(
    () => rois.find((r) => r.roi_id === selectedRoiId) ?? null,
    [rois, selectedRoiId],
  );
  const selectedAtlasRoi = useMemo(
    () => (atlas?.rois.find((r) => r.roi_id === selectedRoiId) ?? null),
    [atlas, selectedRoiId],
  );
  const selectedSat = useMemo(
    () => tles.find((s) => s.norad_id === selectedNoradId) ?? null,
    [tles, selectedNoradId],
  );

  // Automatic spatial proximity cross-match: USGS M>=4.5 or EONET within < 250 km of Semis / Energy / Minerals ROIs
  const hazardAlerts = useMemo<HazardRoiAlert[]>(() => {
    if (!atlas || !hazards?.events?.length) return [];
    const alerts: HazardRoiAlert[] = [];
    const watchRois = atlas.rois.filter(
      (r) => r.category === "semiconductor" || r.category === "energy" || r.category === "minerals" || r.category === "chokepoint",
    );
    for (const ev of hazards.events) {
      if (ev.source === "usgs" && (ev.magnitude ?? 0) < 4.5) continue;
      for (const r of watchRois) {
        if (Math.abs(ev.lat - r.lat) > 2.8) continue;
        const dKm = haversineKm(ev.lat, ev.lon, r.lat, r.lon);
        if (dKm <= 250) {
          alerts.push({
            alertId: `${ev.event_id}:${r.roi_id}`,
            hazard: ev,
            roi: r,
            distanceKm: dKm,
          });
        }
      }
    }
    alerts.sort((a, b) => a.distanceKm - b.distanceKm);
    return alerts.slice(0, 24);
  }, [atlas, hazards]);

  // Real SGP4 next S2/S1 pass predictions for top active ROIs shown in Sitrep Drawer
  const criticalPasses = useMemo(() => {
    if (!tles.length || !atlas) return [];
    const compiled = compileSatRecs(tles);
    const refDate = liveMode || !tVCutoff ? new Date() : new Date(tVCutoff);
    const targets = ["roi_hormuz", "roi_suez", "roi_tsmc_tainan", "roi_malacca", "roi_escondida_mine"];
    return targets
      .map((id) => atlas.rois.find((r) => r.roi_id === id))
      .filter((r): r is NonNullable<typeof r> => Boolean(r))
      .map((r) => {
        const pred = computeNextPassesForRoi(compiled, r.lat, r.lon, refDate, 72);
        return { roiId: r.roi_id, roiName: r.name, s2: pred.nextS2, s1: pred.nextS1 };
      });
  }, [tles, atlas, liveMode, tVCutoff]);

  const selectedSatPasses: OverpassEvent[] = useMemo(() => {
    if (!selectedSat || !bundle?.passes) return [];
    return bundle.passes.passes
      .filter((p) => p.norad_id === selectedSat.norad_id)
      .slice(0, 12);
  }, [selectedSat, bundle]);

  const selectedSatChips: ChipArtifact[] = useMemo(() => {
    if (!selectedSat || !bundle?.chips) return [];
    const nameKey = selectedSat.name.toLowerCase();
    return Object.values(bundle.chips.chips_by_id)
      .filter((c) => {
        const p = c.platform.toLowerCase();
        return nameKey.includes(p) || p.includes(nameKey.split(" ")[0]);
      })
      .slice(0, 8);
  }, [selectedSat, bundle]);

  const handleSelectRoi = useCallback(
    (roiId: string) => {
      setSelectedRoiId(roiId);
      setSelectedNoradId(null);
      setTrackSatNoradId(null);
      setActiveTab("globe");
      const activeMatch = rois.find((x) => x.roi_id === roiId);
      const atlasMatch = atlas?.rois.find((x) => x.roi_id === roiId);
      const target = activeMatch ?? atlasMatch;
      if (target) {
        setFocusTarget({
          lat: target.lat,
          lon: target.lon,
          bbox: target.bbox,
          altMeters: activeMatch
            ? computeAdaptiveRoiAltMeters(activeMatch)
            : atlasMatch?.default_alt_m ?? 20_000,
          leftInsetPx: 0,
          rightInsetPx: RIGHT_DRAWER_WIDTH_PX,
          nonce: Date.now(),
        });
      }
    },
    [rois, atlas],
  );

  const handleSelectCorridor = useCallback((corridor: CorridorBookmark) => {
    setActiveTab("globe");
    setActiveCategories(corridor.categories);
    if (corridor.enableSubsea) setShowSubsea(true);
    setSelectedRoiId(null);
    setSelectedNoradId(null);
    setTrackSatNoradId(null);
    setFocusTarget({
      lat: corridor.lat,
      lon: corridor.lon,
      altMeters: corridor.altMeters,
      nonce: Date.now(),
    });
  }, []);

  const handleRunAtlasShock = useCallback(
    (roiId: string, magnitude: number, channel: AtlasChannel) => {
      if (!atlas) return;
      const res = simulateAtlasShock(atlas, roiId, magnitude, { channel, maxHops: 4 });
      setAtlasShock(res);
      setShockSimOpen(true);
      const seed = atlas.rois.find((r) => r.roi_id === roiId);
      if (seed) {
        setFocusTarget({
          lat: seed.lat,
          lon: seed.lon,
          altMeters: 6_800_000,
          nonce: Date.now(),
        });
      }
    },
    [atlas],
  );

  const handleSelectHazard = useCallback((h: HazardEvent) => {
    setActiveTab("globe");
    setShowHazards(true);
    setFocusTarget({
      lat: h.lat,
      lon: h.lon,
      altMeters: 1_800_000,
      nonce: Date.now(),
    });
  }, []);

  const handleSelectCable = useCallback((cable: SubseaCableFeature) => {
    setActiveTab("globe");
    setShowSubsea(true);
    const coords = cable.geometry.type === "LineString"
      ? (cable.geometry.coordinates as number[][])
      : ((cable.geometry.coordinates as number[][][])[0] ?? []);
    if (coords.length > 0) {
      const mid = coords[Math.floor(coords.length / 2)];
      if (mid && mid.length >= 2) {
        setFocusTarget({ lat: mid[1], lon: mid[0], altMeters: 5_500_000, nonce: Date.now() });
      }
    }
  }, []);

  const handleSelectSatellite = useCallback((noradId: number) => {
    setSelectedNoradId(noradId);
    setSelectedRoiId(null);
    setActiveTab("globe");
  }, []);

  const handleRunWhatIf = useCallback(
    (nodeId: string, magnitude: number) => {
      if (!bundle?.graph) return;
      const res = simulateClientWhatIf(bundle.graph, nodeId, magnitude);
      setWhatIfResult(res);
    },
    [bundle],
  );

  const handleInjectShockFromRoi = useCallback(
    (nodeId: string) => {
      if (!bundle?.graph) return;
      const res = simulateClientWhatIf(bundle.graph, nodeId, -0.5);
      setWhatIfResult(res);
      setActiveTab("graph");
    },
    [bundle],
  );

  const handleResetCamera = useCallback(() => {
    setSelectedRoiId(null);
    setSelectedNoradId(null);
    setFocusTarget({
      lat: GLOBAL_RESET_VIEW.lat,
      lon: GLOBAL_RESET_VIEW.lon,
      altMeters: GLOBAL_RESET_VIEW.altMeters,
      nonce: Date.now(),
    });
  }, []);

  const handleCameraChange = useCallback(
    (cam: { lat: number; lon: number; altMeters: number }) => {
      camUrlRef.current = cam;
      scheduleUrlSync();
    },
    [scheduleUrlSync],
  );

  // Restore permalink parameters once after bundle loads
  useEffect(() => {
    if (loading || urlInitAppliedRef.current || typeof window === "undefined") return;
    urlInitAppliedRef.current = true;
    const sp = new URLSearchParams(window.location.search);
    const srcParam = sp.get("source") as ImagerySource | null;
    const band = sp.get("band") as UnifiedSpectralMode | null;
    if (srcParam && srcParam in IMAGERY_SOURCE_MAP) {
      setImagerySource(srcParam);
      if (band && band in SPECTRAL_MODE_MAP && isModeSupportedBySource(srcParam, band)) {
        setSpectralMode(band);
      } else {
        setSpectralMode(getDefaultModeForSource(srcParam));
      }
    } else if (band === "base") {
      setImagerySource("esri");
      setSpectralMode("rgb");
    } else if (band && band in SPECTRAL_MODE_MAP) {
      setSpectralMode(band);
    }
    if (sp.get("hires") === "1") setHiResEnabled(true);
    const tv = sp.get("tv");
    if (tv) {
      setLiveMode(false);
      setTVCutoff(tv);
    }
    const roiParam = sp.get("roi");
    const lat = Number(sp.get("lat"));
    const lon = Number(sp.get("lon"));
    const alt = Number(sp.get("alt"));
    if (roiParam && rois.some((r) => r.roi_id === roiParam)) {
      setSelectedRoiId(roiParam);
      const r = rois.find((x) => x.roi_id === roiParam)!;
      setFocusTarget({
        lat: Number.isFinite(lat) && sp.has("lat") ? lat : r.lat,
        lon: Number.isFinite(lon) && sp.has("lon") ? lon : r.lon,
        altMeters: Number.isFinite(alt) && alt >= 500 ? alt : computeAdaptiveRoiAltMeters(r),
        leftInsetPx: 0,
        rightInsetPx: RIGHT_DRAWER_WIDTH_PX,
        nonce: Date.now(),
      });
    } else if (sp.has("lat") && sp.has("lon") && Number.isFinite(lat) && Number.isFinite(lon)) {
      setFocusTarget({
        lat,
        lon,
        altMeters: Number.isFinite(alt) && alt >= 500 ? alt : GLOBAL_RESET_VIEW.altMeters,
        nonce: Date.now(),
      });
    }
  }, [loading, rois]);

  // Debounced URL permalink sync via history.replaceState (zero pushState spam)
  useEffect(() => {
    if (loading || typeof window === "undefined") return;
    const id = window.setTimeout(() => {
      const sp = new URLSearchParams();
      if (selectedRoiId) sp.set("roi", selectedRoiId);
      const c = camUrlRef.current;
      sp.set("lat", c.lat.toFixed(3));
      sp.set("lon", c.lon.toFixed(3));
      sp.set("alt", String(Math.round(c.altMeters)));
      if (imagerySource !== "auto") sp.set("source", imagerySource);
      sp.set("band", spectralMode);
      if (hiResEnabled) sp.set("hires", "1");
      if (!liveMode && tVCutoff) sp.set("tv", tVCutoff);
      const next = `${window.location.pathname}?${sp.toString()}`;
      if (next !== `${window.location.pathname}${window.location.search}`) {
        window.history.replaceState(null, "", next);
      }
    }, 600);
    return () => window.clearTimeout(id);
  }, [loading, selectedRoiId, imagerySource, spectralMode, hiResEnabled, liveMode, tVCutoff]);

  // Global keyboard shortcuts (Cmd/Ctrl+K palette, 1-5 bands, M 10m, C clouds, S swipe, R reset)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((v) => !v);
        return;
      }
      const el = e.target as HTMLElement | null;
      const tag = el?.tagName;
      if (tag === "TEXTAREA" || tag === "SELECT") return;
      if (tag === "INPUT" && (el as HTMLInputElement).type !== "range") return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;

      const k = e.key.toLowerCase();
      if (k === "1" && isModeSupportedBySource(imagerySource, "auto")) setSpectralMode("auto");
      else if (k === "2" && isModeSupportedBySource(imagerySource, "rgb")) setSpectralMode("rgb");
      else if (k === "3" && isModeSupportedBySource(imagerySource, "swir")) setSpectralMode("swir");
      else if (k === "4" && isModeSupportedBySource(imagerySource, "ir")) setSpectralMode("ir");
      else if (k === "5" && isModeSupportedBySource(imagerySource, "night")) setSpectralMode("night");
      else if (k === "m") setHiResEnabled((v) => !v);
      else if (k === "c") setHideMpcClouds((v) => !v);
      else if (k === "d") setMeasureMode((v) => !v);
      else if (k === "t") setShowTerminator((v) => !v);
      else if (k === "k") setShowSubsea((v) => !v);
      else if (k === "w") {
        setShockSimOpen((v) => !v);
        setSelectedRoiId(null);
        setSelectedNoradId(null);
      }
      else if (k === "escape") {
        setMeasureMode(false);
        setShockSimOpen(false);
        setSitrepOpen(false);
      }
      else if (k === "s") setGlobalSwipe((v) => !v);
      else if (k === "r") {
        setTrackSatNoradId(null);
        handleResetCamera();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [imagerySource, spectralMode, handleResetCamera]);

  const toggleLayer = (key: string) => {
    setEnabledLayers((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const chipCount = bundle?.chips?.total_chips ?? 0;
  const occludedCount = bundle?.chips?.optical_occluded_count ?? 0;

  return (
    <div className="flex h-screen w-screen flex-col overflow-hidden bg-canvas text-ink">
      {/* Thin Top Bar (42px) */}
      <header className="flex h-[42px] shrink-0 items-center justify-between border-b border-rule bg-surface px-3.5">
        <div className="flex h-full items-center gap-6">
          <div className="flex items-baseline gap-2">
            <span className="text-[13px] font-semibold tracking-[-0.01em] text-ink">
              Neton
            </span>
            <span className="font-mono text-[11px] text-inkDim">v7</span>
          </div>

          <nav className="flex h-full items-center gap-5">
            {(
              [
                { id: "globe", label: "Orbital Globe" },
                { id: "graph", label: "Causal Graph" },
                { id: "health", label: "Sensor Health" },
                { id: "market", label: "Market Shadow" },
              ] as const
            ).map((tab) => {
              const active = activeTab === tab.id;
              return (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setActiveTab(tab.id)}
                  className={`relative flex h-full items-center gap-1.5 text-[12px] font-medium transition-colors ${
                    active ? "text-ink" : "text-inkMuted hover:text-ink"
                  }`}
                >
                  <span>{tab.label}</span>
                  {tab.id === "market" && (
                    <span className="font-mono text-[10px] text-inkDim">RO</span>
                  )}
                  {active && (
                    <span className="absolute inset-x-0 bottom-0 h-[2px] bg-accent" />
                  )}
                </button>
              );
            })}
          </nav>
        </div>

        <div className="hidden items-center gap-4 font-mono text-[11px] tabular-nums text-inkMuted lg:flex">
          <button
            type="button"
            onClick={() => setPaletteOpen(true)}
            className="flex items-center gap-1.5 border border-rule bg-elevated px-2 py-0.5 text-[10px] text-inkMuted transition-colors hover:border-inkDim hover:text-ink"
            title="Jump to ROI or ticker (Cmd/Ctrl+K)"
          >
            <Search className="h-3 w-3" strokeWidth={1.5} />
            <span>Jump</span>
            <span className="text-inkDim">⌘K</span>
          </button>
          <span>
            <span className="text-ink">{tles.length}</span>{" "}
            <span className="text-inkDim">sats</span>
          </span>
          <span>
            <span className="text-ink">{atlas?.count_total ?? rois.length}</span>{" "}
            <span className="text-inkDim">ROIs</span>
          </span>
          <span>
            <span className="text-ink">{atlas?.edge_count ?? 0}</span>{" "}
            <span className="text-inkDim">arcs</span>
          </span>
          <span>
            <span className={hazardAlerts.length > 0 ? "text-crit" : "text-ink"}>
              {hazards?.count ?? 0}
            </span>{" "}
            <span className="text-inkDim">hazards</span>
          </span>
          {occludedCount > 0 && (
            <span className="text-warn">
              {occludedCount} cloud fb
            </span>
          )}
          <span className="border-l border-rule pl-4 text-inkDim">
            {bundle?.manifest
              ? `Updated ${formatRelativeAge(bundle.manifest.generated_at_utc)} ago`
              : "Loading"}
          </span>
        </div>
      </header>

      {/* Main Workspace */}
      <div className="relative flex flex-1 overflow-hidden">
        {loading && (
          <div className="flex h-full w-full items-center justify-center font-mono text-[11px] text-inkDim">
            Loading Neton v7 bundle…
          </div>
        )}

        {!loading && activeTab === "globe" && (
          <>
            {/* Collapsible Docked Left Rail (268px) */}
            {leftRailOpen ? (
              <aside className="z-10 flex w-[268px] shrink-0 flex-col border-r border-rule bg-surface">
                {/* Unified Spectral Mode & Opacity */}
                <div className="border-b border-rule px-3.5 py-2.5">
                  <div className="mb-2 flex items-center justify-between gap-2">
                    <div className="flex items-baseline gap-2">
                      <span className="text-[11px] font-medium text-inkMuted">
                        Imagery
                      </span>
                      <span
                        className={`font-mono text-[10px] ${
                          activeModeSpec.scope === "global"
                            ? "text-accent"
                            : activeModeSpec.scope === "rois"
                              ? "text-warn"
                              : "text-inkDim"
                        }`}
                      >
                        {activeModeSpec.scopeLabel}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => setRefreshNonce((n) => n + 1)}
                        aria-label="Refresh global layers"
                        title="Refresh global rolling imagery"
                        className="text-inkDim transition-colors hover:text-ink"
                      >
                        <RefreshCw
                          className={`h-3 w-3 ${gibsStatus.loading ? "text-accent" : ""}`}
                          strokeWidth={1.5}
                        />
                      </button>
                      <button
                        type="button"
                        onClick={() => setLeftRailOpen(false)}
                        aria-label="Collapse sidebar"
                        className="text-inkDim transition-colors hover:text-ink"
                      >
                        <PanelLeftClose className="h-3.5 w-3.5" strokeWidth={1.5} />
                      </button>
                    </div>
                  </div>

                  {/* Explicit Source selector */}
                  <div className="mb-2 border-b border-ruleSubtle pb-1.5">
                    <div className="mb-1 flex items-center justify-between">
                      <span className="text-[10px] text-inkDim">Source</span>
                      <span className="font-mono text-[9.5px] text-inkMuted">
                        {IMAGERY_SOURCE_MAP[imagerySource].resolutionLabel}
                      </span>
                    </div>
                    <div className="flex flex-nowrap items-center justify-between gap-x-1.5 font-mono text-[10px]">
                      {IMAGERY_SOURCES.map((src) => {
                        const active = imagerySource === src.id;
                        return (
                          <button
                            key={src.id}
                            type="button"
                            title={src.description}
                            onClick={() => {
                              setImagerySource(src.id);
                              if (!isModeSupportedBySource(src.id, spectralMode)) {
                                setSpectralMode(getDefaultModeForSource(src.id));
                              }
                              if (compareSource === src.id) {
                                setCompareSource(src.id === "esri" ? "gibs" : "esri");
                              }
                            }}
                            className={`relative pb-0.5 transition-colors ${
                              active
                                ? "text-ink"
                                : "text-inkDim hover:text-inkMuted"
                            }`}
                          >
                            {src.label}
                            {active && (
                              <span className="absolute inset-x-0 bottom-[-1px] h-[1.5px] bg-accent" />
                            )}
                          </button>
                        );
                      })}
                    </div>
                    {imagerySource === "esri" && (
                      <div className="mt-1.5 flex items-center justify-between font-mono text-[10px]">
                        <span className="text-inkDim">Anomaly layer</span>
                        <button
                          type="button"
                          onClick={() => setChangeOverlay((v) => !v)}
                          title="Overlay only anomalous R2 DIFF pixels and FIRMS detections over Esri World Imagery"
                          className={`transition-colors ${
                            changeOverlay
                              ? "text-accent underline underline-offset-4"
                              : "text-inkMuted hover:text-ink"
                          }`}
                        >
                          {changeOverlay ? "Change overlay: on" : "Change overlay"}
                        </button>
                      </div>
                    )}
                  </div>

                  {/* Clean 3-row underlined mode selector (11 modes; unsupported dimmed with tooltip) */}
                  {[SPECTRAL_MODES.slice(0, 4), SPECTRAL_MODES.slice(4, 8), SPECTRAL_MODES.slice(8)].map(
                    (row, rowIdx) => (
                      <div
                        key={rowIdx}
                        className={`grid grid-cols-4 gap-x-2 border-b border-ruleSubtle ${
                          rowIdx > 0 ? "pt-1.5" : ""
                        }`}
                      >
                        {row.map((m) => {
                          const supported = isModeSupportedBySource(imagerySource, m.id);
                          const active = spectralMode === m.id && supported;
                          return (
                            <button
                              key={m.id}
                              type="button"
                              disabled={!supported}
                              title={
                                supported
                                  ? m.availableHint
                                  : `${m.label} unavailable on ${IMAGERY_SOURCE_MAP[imagerySource].label}. ${m.availableHint}`
                              }
                              onClick={() => {
                                setSpectralMode(m.id);
                                if (!m.gibs) setGlobalSwipe(false);
                              }}
                              className={`relative pb-1.5 pt-0.5 text-left font-mono text-[10.5px] transition-colors ${
                                !supported
                                  ? "cursor-not-allowed text-inkDim/45"
                                  : active
                                    ? "text-ink"
                                    : "text-inkDim hover:text-inkMuted"
                              }`}
                            >
                              {m.shortLabel}
                              {active && (
                                <span className="absolute inset-x-0 bottom-[-1px] h-[1.5px] bg-accent" />
                              )}
                            </button>
                          );
                        })}
                      </div>
                    ),
                  )}

                  <div className="mt-2.5 flex items-center gap-2.5">
                    <span className="text-[11px] text-inkDim">Opacity</span>
                    <input
                      type="range"
                      min={0}
                      max={100}
                      value={Math.round(chipOpacity * 100)}
                      onChange={(e) => setChipOpacity(Number(e.target.value) / 100)}
                      aria-label="Imagery overlay opacity"
                      className="neton-slider h-1 flex-1 cursor-pointer bg-rule"
                    />
                    <span className="w-8 text-right font-mono text-[10px] tabular-nums text-inkMuted">
                      {Math.round(chipOpacity * 100)}%
                    </span>
                  </div>

                  {/* Priority Policy (Newest first vs Detail first) */}
                  <div className="mt-2 flex items-center justify-between gap-2 font-mono text-[10px]">
                    <span className="text-inkDim">Priority</span>
                    <div className="flex items-center gap-3">
                      <button
                        type="button"
                        onClick={() => setLayerPriority("newest")}
                        className={`transition-colors ${
                          layerPriority === "newest" ? "text-accent underline underline-offset-4" : "text-inkDim hover:text-inkMuted"
                        }`}
                      >
                        Newest
                      </button>
                      <button
                        type="button"
                        onClick={() => setLayerPriority("detail")}
                        className={`transition-colors ${
                          layerPriority === "detail" ? "text-accent underline underline-offset-4" : "text-inkDim hover:text-inkMuted"
                        }`}
                      >
                        Detail
                      </button>
                    </div>
                  </div>

                  {/* Global swipe, Measure, MPC 10m & auto-refresh micro-row */}
                  <div className="mt-2 flex flex-wrap items-center justify-between gap-x-2 gap-y-1 font-mono text-[10px]">
                    <button
                      type="button"
                      onClick={() => {
                        setGlobalSwipe((v) => {
                          const next = !v;
                          if (next && (!compareSource || compareSource === imagerySource)) {
                            setCompareSource(imagerySource === "esri" ? "gibs" : "esri");
                          }
                          return next;
                        });
                      }}
                      title="Full-screen split comparison (shortcut S)"
                      className={`transition-colors ${
                        globalSwipe ? "text-accent" : "text-inkMuted hover:text-ink"
                      }`}
                    >
                      {globalSwipe
                        ? imagerySource === "auto" || imagerySource === "gibs"
                          ? "Swipe: 7d"
                          : imagerySource === "r2"
                            ? "Swipe: T_t−1"
                            : "Swipe: on"
                        : "Swipe"}
                    </button>
                    <button
                      type="button"
                      onClick={() => setMeasureMode((v) => !v)}
                      title="Measure geodesic distance between 2 clicks (shortcut D)"
                      className={`flex items-center gap-1 transition-colors ${
                        measureMode ? "text-accent" : "text-inkMuted hover:text-ink"
                      }`}
                    >
                      <Ruler className="h-3 w-3" strokeWidth={1.5} />
                      <span>{measureMode ? "Measuring" : "Measure"}</span>
                    </button>
                    {imagerySource === "auto" && (
                      <button
                        type="button"
                        onClick={() => setHiResEnabled((v) => !v)}
                        title="Stream 10m–30m Sentinel-2 / Sentinel-1 / Landsat from Microsoft Planetary Computer when zoomed < 220 km"
                        className={`transition-colors ${
                          hiResEnabled ? "text-accent" : "text-inkMuted hover:text-ink"
                        }`}
                      >
                        {hiResEnabled ? "10m: on" : "10m zoom"}
                      </button>
                    )}
                    {(hiResEnabled || imagerySource === "s2" || imagerySource === "landsat") && (
                      <button
                        type="button"
                        onClick={() => setHideMpcClouds((v) => !v)}
                        title="Hide cloudy MPC scenes (>25% cloud) and show Esri base instead"
                        className={`transition-colors ${
                          hideMpcClouds ? "text-warn" : "text-inkDim hover:text-inkMuted"
                        }`}
                      >
                        {hideMpcClouds ? "Esri base" : "Hide clouds"}
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => setShowAllChips((v) => !v)}
                      title="Show all R2 raster chips simultaneously instead of selected ROI only"
                      className={`transition-colors ${
                        showAllChips ? "text-accent" : "text-inkDim hover:text-inkMuted"
                      }`}
                    >
                      {showAllChips ? "All chips: on" : "All chips"}
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        setAutoRefreshMin((m) => (m === 30 ? 15 : m === 15 ? 0 : 30))
                      }
                      title="Cycle auto-refresh interval for live GIBS layers"
                      className="text-inkDim transition-colors hover:text-inkMuted"
                    >
                      {autoRefreshMin === 0 ? "Auto: off" : `Auto: ${autoRefreshMin}m`}
                    </button>
                  </div>

                  {/* Cross-source Swipe picker when Swipe is active on a fixed source */}
                  {globalSwipe &&
                    imagerySource !== "auto" &&
                    imagerySource !== "gibs" &&
                    imagerySource !== "r2" && (
                      <div className="mt-1.5 flex items-center justify-between gap-2 border-t border-ruleSubtle pt-1.5 font-mono text-[10px]">
                        <span className="text-inkDim">Compare</span>
                        <div className="flex items-center gap-2">
                          {(["esri", "gibs", "s2", "s1", "landsat"] as ImagerySource[])
                            .filter((s) => s !== imagerySource)
                            .map((s) => (
                              <button
                                key={s}
                                type="button"
                                onClick={() => setCompareSource(s)}
                                className={
                                  compareSource === s
                                    ? "text-accent underline underline-offset-4"
                                    : "text-inkDim hover:text-inkMuted"
                                }
                              >
                                {IMAGERY_SOURCE_MAP[s].label}
                              </button>
                            ))}
                        </div>
                      </div>
                    )}

                  {/* Explicit bitemporal provenance line */}
                  <div className="mt-2 space-y-0.5 border-t border-ruleSubtle pt-1.5 font-mono text-[9.5px] tabular-nums text-inkDim">
                    {imagerySource === "esri" ? (
                      <div className="truncate">
                        {changeOverlay
                          ? "Esri static ≤1m · DIFF + FIRMS anomalies"
                          : "Esri World Imagery (static ≤1m)"}
                      </div>
                    ) : imagerySource === "s2" ||
                      imagerySource === "s1" ||
                      imagerySource === "landsat" ? (
                      <div className="truncate text-accent">
                        {gibsStatus.hiResInfo ??
                          `${IMAGERY_SOURCE_MAP[imagerySource].label} (${IMAGERY_SOURCE_MAP[imagerySource].resolutionLabel})`}
                      </div>
                    ) : imagerySource === "gibs" ? (
                      <div className="truncate">
                        Global rolling (NRT, GIBS · {gibsStatus.effectiveDate ?? "…"})
                      </div>
                    ) : imagerySource === "r2" ? (
                      <div className="truncate text-accent">
                        Verified R2 chips (SHA-256 · {mosaicStats.rendered}/{mosaicStats.total})
                      </div>
                    ) : activeModeSpec.gibs ? (
                      <div className="truncate">
                        {gibsStatus.staticBaseActive
                          ? "Static base (Esri · GIBS faded at zoom)"
                          : `Global rolling (NRT, GIBS · ${gibsStatus.effectiveDate ?? "…"})`}
                      </div>
                    ) : (
                      <div className="truncate text-warn">
                        {activeModeSpec.scope === "hires"
                          ? "Enable 10m zoom or pin S2/S1/Landsat"
                          : "No public global feed · ROIs only"}
                      </div>
                    )}
                    {imagerySource === "auto" && gibsStatus.hiResInfo && (
                      <div className="truncate text-accent">{gibsStatus.hiResInfo}</div>
                    )}
                    {(imagerySource === "auto" || (imagerySource === "esri" && changeOverlay)) && (
                      <div className="truncate">
                        Verified R2 (SHA-256 · {mosaicStats.rendered}/{mosaicStats.total} chips)
                      </div>
                    )}
                  </div>
                </div>

                {/* Layer Toggles (flat, divider-free rows) */}
                <div className="border-b border-rule px-3.5 py-2.5">
                  <div className="mb-1.5 flex items-center justify-between">
                    <span className="text-[11px] font-medium text-inkMuted">Layers</span>
                    <button
                      type="button"
                      onClick={() =>
                        setRoiColorMode((m) => (m === "surprise" ? "countdown" : "surprise"))
                      }
                      className="font-mono text-[10px] text-accent transition-colors hover:text-ink"
                    >
                      {roiColorMode === "surprise" ? "By surprise" : "By overpass"}
                    </button>
                  </div>
                  <div className="space-y-0.5">
                    {LAYER_META.map((layer) => {
                      const snap = bundle?.layers?.layers?.[layer.key];
                      const on = enabledLayers[layer.key] !== false;
                      return (
                        <button
                          key={layer.key}
                          type="button"
                          onClick={() => toggleLayer(layer.key)}
                          className={`flex w-full items-center justify-between rounded-[2px] px-1.5 py-1 text-left text-[12px] transition-colors ${
                            on
                              ? "text-ink hover:bg-elevated"
                              : "text-inkDim hover:bg-elevated/60 hover:text-inkMuted"
                          }`}
                        >
                          <span className="flex items-center gap-2 truncate">
                            <span
                              className="h-[5px] w-[5px] shrink-0 rounded-full transition-opacity"
                              style={{
                                backgroundColor: on ? layer.dot : "#3D4552",
                                opacity: on ? 1 : 0.7,
                              }}
                            />
                            <span className="truncate">{layer.label}</span>
                          </span>
                          {snap && (
                            <span
                              className={`ml-2 shrink-0 font-mono text-[10px] tabular-nums ${
                                snap.status === "OK"
                                  ? "text-inkMuted"
                                  : snap.status === "AUTH_REQUIRED"
                                    ? "text-warn"
                                    : "text-crit"
                              }`}
                            >
                              {snap.status === "OK" ? snap.item_count : snap.status === "AUTH_REQUIRED" ? "key" : "off"}
                            </span>
                          )}
                          {!snap && layer.key === "chips" && (
                            <span className="ml-2 shrink-0 font-mono text-[10px] tabular-nums text-inkMuted">
                              {chipCount}
                            </span>
                          )}
                          {!snap && layer.key === "vision" && bundle?.visionSummary && (
                            <span className="ml-2 shrink-0 font-mono text-[10px] tabular-nums text-inkMuted">
                              {bundle.visionSummary.detections_count}
                            </span>
                          )}
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* ROI Watchlist (1px horizontal dividers, quick filters & status tags) */}
                <div className="flex flex-1 flex-col overflow-hidden">
                  <div className="border-b border-rule px-3.5 py-2">
                    <div className="flex items-center justify-between">
                      <span className="text-[11px] font-medium text-inkMuted">
                        Watchlist
                      </span>
                      <span className="font-mono text-[10px] tabular-nums text-inkDim">
                        {rois.length} ROIs
                      </span>
                    </div>
                    <div className="mt-1.5 flex items-center gap-3 font-mono text-[10px]">
                      {(
                        [
                          { id: "all", label: "All" },
                          { id: "pairs", label: "Pairs" },
                          { id: "clouded", label: "Clouded" },
                          { id: "alerts", label: "Alerts" },
                        ] as const
                      ).map((f) => {
                        const active = watchlistFilter === f.id;
                        return (
                          <button
                            key={f.id}
                            type="button"
                            onClick={() => setWatchlistFilter(f.id)}
                            className={`transition-colors ${
                              active
                                ? "text-ink underline decoration-accent underline-offset-4"
                                : "text-inkDim hover:text-inkMuted"
                            }`}
                          >
                            {f.label}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                  <div className="flex-1 overflow-y-auto">
                    <div className="divide-y divide-ruleSubtle">
                      {[...rois]
                        .filter((roi) => {
                          const pairs = bundle?.chips?.pairs_by_roi?.[roi.roi_id] ?? [];
                          const hasPair = pairs.some((p) => p.pair_valid);
                          const isClouded = pairs.some(
                            (p) => p.sensor !== "SAR_C" && p.optical_occluded,
                          );
                          const nu = filteredSurpriseByRoi[roi.roi_id]?.max_abs_surprise ?? 0;
                          if (watchlistFilter === "pairs") return hasPair;
                          if (watchlistFilter === "clouded") return isClouded;
                          if (watchlistFilter === "alerts") return nu >= 1.0;
                          return true;
                        })
                        .sort((a, b) => {
                          const sa = filteredSurpriseByRoi[a.roi_id]?.max_abs_surprise ?? -1;
                          const sb = filteredSurpriseByRoi[b.roi_id]?.max_abs_surprise ?? -1;
                          if (sb !== sa) return sb - sa;
                          return a.name.localeCompare(b.name);
                        })
                        .map((roi) => {
                          const ev = filteredSurpriseByRoi[roi.roi_id];
                          const pairs = bundle?.chips?.pairs_by_roi?.[roi.roi_id] ?? [];
                          const hasPair = pairs.some((p) => p.pair_valid);
                          const hasSar = pairs.some((p) => p.sensor === "SAR_C");
                          const isOccluded = pairs.some(
                            (p) => p.sensor !== "SAR_C" && p.optical_occluded,
                          );
                          const isSel = selectedRoiId === roi.roi_id;
                          const nu = ev?.max_abs_surprise ?? null;
                          const tag = hasSar
                            ? "SAR"
                            : isOccluded
                              ? "CLD"
                              : hasPair
                                ? "PAIR"
                                : "—";
                          const tagColor = hasSar
                            ? isOccluded
                              ? "text-warn"
                              : "text-accent"
                            : isOccluded
                              ? "text-warn"
                              : hasPair
                                ? "text-ok"
                                : "text-inkDim";
                          const dotColor =
                            nu !== null && nu >= 2
                              ? "#B85D56"
                              : nu !== null && nu >= 1
                                ? "#B89352"
                                : hasPair
                                  ? isOccluded
                                    ? "#B89352"
                                    : "#6B9E78"
                                  : "#3D4552";

                          return (
                            <button
                              key={roi.roi_id}
                              type="button"
                              onClick={() => handleSelectRoi(roi.roi_id)}
                              className={`relative flex w-full items-center justify-between gap-2 px-3.5 py-2 text-left transition-colors ${
                                isSel ? "bg-elevated" : "hover:bg-elevated/60"
                              }`}
                            >
                              {isSel && (
                                <span className="absolute inset-y-0 left-0 w-[2px] bg-accent" />
                              )}
                              <div className="min-w-0">
                                <div className="flex items-center gap-1.5">
                                  <span
                                    className="h-[5px] w-[5px] shrink-0 rounded-full"
                                    style={{ backgroundColor: dotColor }}
                                  />
                                  <span className="truncate text-[12px] font-medium text-ink">
                                    {roi.name}
                                  </span>
                                </div>
                                <div className="mt-0.5 pl-[11px] font-mono text-[10px] text-inkDim">
                                  {roi.country} · {roi.category.replace("_", " ")}
                                </div>
                              </div>
                              <div className="flex shrink-0 items-center gap-2 font-mono text-[10px] tabular-nums">
                                <span className={tagColor}>{tag}</span>
                                <span
                                  className={`w-6 text-right text-[11px] ${
                                    nu !== null && nu >= 2
                                      ? "text-crit"
                                      : nu !== null && nu >= 1
                                        ? "text-warn"
                                        : nu !== null
                                          ? "text-ink"
                                          : "text-inkDim"
                                  }`}
                                >
                                  {nu !== null ? nu.toFixed(1) : "—"}
                                </span>
                              </div>
                            </button>
                          );
                        })}
                    </div>
                  </div>
                </div>

                {whatIfResult && (
                  <div className="border-t border-rule bg-elevated px-3.5 py-2 text-[11px]">
                    <div className="flex items-center justify-between">
                      <span className="font-medium text-crit">Shock simulation active</span>
                      <button
                        type="button"
                        onClick={() => setWhatIfResult(null)}
                        className="font-mono text-[10px] text-inkMuted hover:text-ink"
                      >
                        Clear
                      </button>
                    </div>
                    <div className="mt-0.5 truncate font-mono text-[10px] tabular-nums text-inkMuted">
                      {whatIfResult.shockNodeId} · {Math.round(whatIfResult.shockMagnitude * 100)}%
                    </div>
                  </div>
                )}
              </aside>
            ) : (
              <button
                type="button"
                onClick={() => setLeftRailOpen(true)}
                aria-label="Expand sidebar"
                className="absolute left-3 top-3 z-20 flex items-center gap-1.5 border border-rule bg-surface px-2.5 py-1.5 text-[11px] text-inkMuted transition-colors hover:text-ink"
              >
                <PanelLeftOpen className="h-3.5 w-3.5" strokeWidth={1.5} />
                <span>Layers</span>
              </button>
            )}

            {/* Full-Bleed 3D Orbital Globe */}
            <main className="relative flex-1 overflow-hidden">
              {/* Compact Tactical Command Strip (Corridors, Categories, Projection, Arcs, Overlays) */}
              <div className="pointer-events-auto absolute left-3 right-3 top-2.5 z-20 flex flex-wrap items-center justify-between gap-2">
                {/* Corridors & Categories */}
                <div className="flex flex-wrap items-center gap-1 border border-rule bg-surface/90 px-1.5 py-1 backdrop-blur-sm">
                  {CORRIDOR_BOOKMARKS.map((c) => (
                    <button
                      key={c.id}
                      type="button"
                      onClick={() => handleSelectCorridor(c)}
                      title={c.description}
                      className="px-1.5 py-0.5 font-mono text-[10px] text-inkMuted transition-colors hover:bg-elevated hover:text-ink"
                    >
                      {c.label}
                    </button>
                  ))}
                  <span className="mx-1 h-3 w-px bg-rule" />
                  <button
                    type="button"
                    onClick={() => setActiveCategories("all")}
                    className={`px-1.5 py-0.5 font-mono text-[10px] transition-colors ${
                      activeCategories === "all"
                        ? "bg-accent/20 text-ink"
                        : "text-inkDim hover:text-inkMuted"
                    }`}
                  >
                    All
                  </button>
                  {ATLAS_CATEGORY_ORDER.map((cat) => {
                    const meta = ATLAS_CATEGORY_META[cat];
                    const active = activeCategories !== "all" && activeCategories.includes(cat);
                    return (
                      <button
                        key={cat}
                        type="button"
                        onClick={() =>
                          setActiveCategories((prev) => {
                            if (prev === "all") return [cat];
                            if (prev.includes(cat)) {
                              const next = prev.filter((x) => x !== cat);
                              return next.length === 0 ? "all" : next;
                            }
                            return [...prev, cat];
                          })
                        }
                        className={`flex items-center gap-1 px-1.5 py-0.5 font-mono text-[10px] transition-colors ${
                          active
                            ? "bg-elevated text-ink"
                            : "text-inkDim hover:text-inkMuted"
                        }`}
                      >
                        <span
                          className="h-[5px] w-[5px] rounded-full"
                          style={{ backgroundColor: meta.color }}
                        />
                        <span>{meta.short}</span>
                      </button>
                    );
                  })}
                </div>

                {/* Projection, Arcs & Tactical Overlays */}
                <div className="flex flex-wrap items-center gap-1 border border-rule bg-surface/90 px-1.5 py-1 font-mono text-[10px] backdrop-blur-sm">
                  {(["3d", "columbus", "2d"] as GlobeProjectionMode[]).map((mode) => (
                    <button
                      key={mode}
                      type="button"
                      onClick={() => setProjectionMode(mode)}
                      className={`px-1.5 py-0.5 transition-colors ${
                        projectionMode === mode
                          ? "bg-accent/20 text-ink"
                          : "text-inkDim hover:text-inkMuted"
                      }`}
                    >
                      {mode === "3d" ? "3D" : mode === "columbus" ? "2.5D" : "2D"}
                    </button>
                  ))}
                  <span className="mx-1 h-3 w-px bg-rule" />
                  <button
                    type="button"
                    onClick={() => setArcMode((m) => (m === "global" ? "focused" : "global"))}
                    className={`px-1.5 py-0.5 transition-colors ${
                      arcMode === "focused" ? "text-accent" : "text-inkDim hover:text-inkMuted"
                    }`}
                    title="Switch between Global Network and Focused Chain"
                  >
                    {arcMode === "focused" ? "Focused" : "Global Net"}
                  </button>
                  <button
                    type="button"
                    onClick={() => setAnimateFlow((v) => !v)}
                    className={`px-1.5 py-0.5 transition-colors ${
                      animateFlow ? "text-accent" : "text-inkDim hover:text-inkMuted"
                    }`}
                    title="Toggle dashed flow visualization on arcs"
                  >
                    Flow
                  </button>
                  <span className="mx-1 h-3 w-px bg-rule" />
                  <button
                    type="button"
                    onClick={() => setShowTerminator((v) => !v)}
                    className={`flex items-center gap-1 px-1.5 py-0.5 transition-colors ${
                      showTerminator ? "text-warn" : "text-inkDim hover:text-inkMuted"
                    }`}
                    title="Toggle solar terminator Day/Night line (T)"
                  >
                    <Sun className="h-3 w-3" />
                    <span>T</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => setShowSubsea((v) => !v)}
                    className={`flex items-center gap-1 px-1.5 py-0.5 transition-colors ${
                      showSubsea ? "text-[#3EC6DE]" : "text-inkDim hover:text-inkMuted"
                    }`}
                    title="Toggle TeleGeography subsea fiber cables (K)"
                  >
                    <Waves className="h-3 w-3" />
                    <span>K</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => setShowHazards((v) => !v)}
                    className={`flex items-center gap-1 px-1.5 py-0.5 transition-colors ${
                      showHazards ? "text-crit" : "text-inkDim hover:text-inkMuted"
                    }`}
                    title="Toggle USGS M>=4.0 & NASA EONET hazards"
                  >
                    <Activity className="h-3 w-3" />
                    <span>{hazards?.count ?? 0}</span>
                  </button>
                  <span className="mx-1 h-3 w-px bg-rule" />
                  <button
                    type="button"
                    onClick={() => {
                      setShockSimOpen((v) => !v);
                      setSelectedRoiId(null);
                      setSelectedNoradId(null);
                    }}
                    className={`flex items-center gap-1 px-1.5 py-0.5 transition-colors ${
                      shockSimOpen || atlasShock ? "bg-crit/20 text-crit" : "text-inkMuted hover:text-ink"
                    }`}
                    title="Interactive What-If Shock Simulator (W)"
                  >
                    <Zap className="h-3 w-3" />
                    <span>Shock</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => setSitrepOpen((v) => !v)}
                    className={`flex items-center gap-1 px-1.5 py-0.5 transition-colors ${
                      sitrepOpen ? "bg-ok/20 text-ok" : "text-inkMuted hover:text-ink"
                    }`}
                    title="Live Sitrep Feed & Proximity Alerts"
                  >
                    <Radio className="h-3 w-3" />
                    <span>Sitrep</span>
                    {hazardAlerts.length > 0 && (
                      <span className="rounded bg-crit px-1 text-[8.5px] text-white">
                        {hazardAlerts.length}
                      </span>
                    )}
                  </button>
                  <select
                    value={activeChannel}
                    onChange={(e) => setActiveChannel(e.target.value as AtlasChannel | "all")}
                    aria-label="Filter arc channel"
                    className="ml-1 border border-rule bg-canvas px-1 py-0.5 font-mono text-[9.5px] text-inkMuted focus:outline-none"
                  >
                    <option value="all">All ch</option>
                    <option value="supply_volume">Supply</option>
                    <option value="input_cost">Cost</option>
                    <option value="revenue_demand">Demand</option>
                    <option value="regulatory_access">Reg</option>
                    <option value="liquidity_funding">Fund</option>
                  </select>
                </div>
              </div>

              <OrbitalGlobe
                rois={rois}
                tles={tles}
                passes={bundle?.passes ?? null}
                chips={bundle?.chips ?? null}
                surprise={effectiveSurprise}
                graph={bundle?.graph ?? null}
                layers={bundle?.layers ?? null}
                assetMasks={bundle?.assetMasks ?? null}
                visionDetections={bundle?.visionDetections ?? null}
                enabledLayers={enabledLayers}
                imagerySource={imagerySource}
                changeOverlay={changeOverlay}
                spectralMode={spectralMode}
                layerPriority={layerPriority}
                showAllChips={showAllChips}
                hiResEnabled={hiResEnabled}
                hideMpcClouds={hideMpcClouds}
                chipOpacity={chipOpacity}
                globalSwipe={globalSwipe}
                compareSource={compareSource}
                measureMode={measureMode}
                onExitMeasure={() => setMeasureMode(false)}
                refreshNonce={refreshNonce}
                liveMode={liveMode}
                tVCutoff={tVCutoff}
                tKCutoff={tKCutoff}
                roiColorMode={roiColorMode}
                selectedRoiId={selectedRoiId}
                selectedNoradId={selectedNoradId}
                whatIfResult={whatIfResult}
                simTimeIso={liveMode ? null : tVCutoff}
                focusTarget={focusTarget}
                onSelectRoi={handleSelectRoi}
                onSelectSatellite={handleSelectSatellite}
                onOpenCausalGraph={() => setActiveTab("graph")}
                onCameraChange={handleCameraChange}
                onMosaicStats={setMosaicStats}
                onGibsStatus={setGibsStatus}
                atlas={atlas}
                activeCategories={activeCategories}
                activeChannel={activeChannel}
                arcMode={arcMode}
                animateFlow={animateFlow}
                showSubsea={showSubsea}
                showTerminator={showTerminator}
                showHazards={showHazards}
                subsea={subsea}
                hazards={hazards}
                hazardAlerts={hazardAlerts}
                atlasShock={atlasShock}
                projectionMode={projectionMode}
                trackSatNoradId={trackSatNoradId}
              />

              {/* Right Contextual Dossier Inspector (ACTIVE_CHIP or STRATEGIC_ATLAS) */}
              {selectedRoi && (
                <div className="absolute right-0 top-0 z-20 h-full w-full max-w-[480px] border-l border-rule bg-surface">
                  <RoiDrawer
                    roi={selectedRoi}
                    chipPairs={bundle?.chips?.pairs_by_roi?.[selectedRoi.roi_id] ?? []}
                    detections={detections}
                    surpriseEvent={filteredSurpriseByRoi[selectedRoi.roi_id] ?? null}
                    nextPass={bundle?.passes?.next_pass_by_roi?.[selectedRoi.roi_id] ?? null}
                    onSelectSatellite={handleSelectSatellite}
                    onInjectShock={handleInjectShockFromRoi}
                    onClose={() => setSelectedRoiId(null)}
                  />
                </div>
              )}

              {!selectedRoi && selectedAtlasRoi && atlas && (
                <div className="absolute right-0 top-0 z-20 h-full w-full max-w-[440px] border-l border-rule bg-surface">
                  <AtlasRoiDrawer
                    roi={selectedAtlasRoi}
                    atlas={atlas}
                    tles={tles}
                    hazardAlerts={hazardAlerts}
                    simTimeMs={liveMode || !tVCutoff ? Date.now() : Date.parse(tVCutoff)}
                    onSelectRoi={handleSelectRoi}
                    onSimulateShock={(roiId) => {
                      setSelectedRoiId(null);
                      handleRunAtlasShock(roiId, -0.6, "supply_volume");
                    }}
                    onClose={() => setSelectedRoiId(null)}
                  />
                </div>
              )}

              {selectedSat && (
                <div className="absolute right-0 top-0 z-20 h-full w-full max-w-[400px] border-l border-rule bg-surface">
                  <SatellitePanel
                    satellite={selectedSat}
                    passes={selectedSatPasses}
                    chips={selectedSatChips}
                    atlasRois={atlas?.rois ?? []}
                    tracking={trackSatNoradId === selectedSat.norad_id}
                    onToggleTrack={() =>
                      setTrackSatNoradId((cur) =>
                        cur === selectedSat.norad_id ? null : selectedSat.norad_id,
                      )
                    }
                    onSelectRoi={handleSelectRoi}
                    onClose={() => {
                      setTrackSatNoradId(null);
                      setSelectedNoradId(null);
                    }}
                  />
                </div>
              )}

              <ShockSimPanel
                open={shockSimOpen}
                atlas={atlas}
                shockResult={atlasShock}
                defaultRoiId={selectedRoiId}
                onRunShock={handleRunAtlasShock}
                onResetShock={() => setAtlasShock(null)}
                onJumpToRoi={(roiId) => {
                  handleSelectRoi(roiId);
                }}
                onClose={() => setShockSimOpen(false)}
              />

              <SitrepDrawer
                open={sitrepOpen}
                hazardAlerts={hazardAlerts}
                hazards={hazards}
                layers={bundle?.layers ?? null}
                tles={bundle?.tles ?? null}
                criticalPasses={criticalPasses}
                onJumpToRoi={handleSelectRoi}
                onJumpToLatLon={(lat, lon, altMeters = 1_800_000) => {
                  setFocusTarget({ lat, lon, altMeters, nonce: Date.now() });
                }}
                onClose={() => setSitrepOpen(false)}
              />
            </main>
          </>
        )}

        {!loading && activeTab === "graph" && bundle?.graph && (
          <div className="h-full w-full overflow-hidden">
            <CausalGraphPanel
              graph={bundle.graph}
              passes={bundle.passes}
              rois={rois}
              whatIfResult={whatIfResult}
              onRunWhatIf={handleRunWhatIf}
              onClearWhatIf={() => setWhatIfResult(null)}
              onSelectRoi={handleSelectRoi}
            />
          </div>
        )}

        {!loading && activeTab === "graph" && !bundle?.graph && (
          <div className="flex h-full w-full items-center justify-center font-mono text-[11px] text-inkDim">
            Causal graph unavailable ({formatUtcShort(bundle?.manifest?.generated_at_utc)}).
          </div>
        )}

        {!loading && activeTab === "health" && (
          <div className="h-full w-full overflow-y-auto">
            <SensorHealthPanel
              health={bundle?.health ?? null}
              surprise={bundle?.surprise ?? null}
              manifest={bundle?.manifest ?? null}
            />
          </div>
        )}

        {!loading && activeTab === "market" && (
          <div className="h-full w-full overflow-y-auto">
            <MarketShadowTab market={bundle?.market ?? null} />
          </div>
        )}
      </div>

      {/* Compact Bottom Dual-Time Ruler (48px) */}
      <TimeTravelBar
        events={events}
        tVMax={tVMax}
        tKMax={tKMax}
        tVCutoff={tVCutoff || tVMax}
        tKCutoff={tKCutoff || tKMax}
        liveMode={liveMode}
        onChangeTV={(iso) => {
          setLiveMode(false);
          setTVCutoff(iso);
        }}
        onChangeTK={(iso) => {
          setLiveMode(false);
          setTKCutoff(iso);
        }}
        onToggleLive={() => {
          setLiveMode((prev) => {
            const next = !prev;
            if (next) {
              setTVCutoff(tVMax);
              setTKCutoff(tKMax);
            }
            return next;
          });
        }}
      />

      <CommandPalette
        open={paletteOpen}
        rois={rois}
        atlasRois={atlas?.rois ?? []}
        satellites={tles}
        hazards={hazards?.events ?? []}
        subseaCables={subsea?.features ?? []}
        onSelectRoi={handleSelectRoi}
        onSelectSatellite={handleSelectSatellite}
        onSelectHazard={handleSelectHazard}
        onSelectCorridor={handleSelectCorridor}
        onSelectCable={handleSelectCable}
        onClose={() => setPaletteOpen(false)}
      />
    </div>
  );
}
