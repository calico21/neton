"use client";

import dynamic from "next/dynamic";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronDown,
  Compass,
  Filter,
  Layers,
  PanelLeftClose,
  PanelLeftOpen,
  Radio,
  RefreshCw,
  Ruler,
  Search,
  SlidersHorizontal,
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
      <div className="flex h-full w-full items-center justify-center bg-canvas font-mono text-[11px] text-inkSubtle">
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
  { key: "vision", label: "AI Detections & Masks", dot: "#D4726A" },
  { key: "gibs", label: "Global rolling (GIBS)", dot: "#74A6CF" },
  { key: "chips", label: "Satellite chips (R2)", dot: "#E8ECF1" },
  { key: "h3", label: "ROI boundaries", dot: "#6E9EC4" },
  { key: "arcs", label: "Supply arcs", dot: "#74A6CF" },
  { key: "orbits", label: "Orbit tracks", dot: "#74AE82" },
  { key: "portwatch", label: "PortWatch chokepoints", dot: "#73A682" },
  { key: "ais", label: "Digitraffic AIS", dot: "#64A19E" },
  { key: "adsb", label: "ADS-B aircraft", dot: "#C99D5B" },
  { key: "asam", label: "ASAM maritime alerts", dot: "#CF7268" },
  { key: "firms", label: "FIRMS thermal", dot: "#C99D5B" },
];

type AutoRefreshMinutes = 0 | 15 | 30;
type WatchlistFilter = "all" | "pairs" | "clouded" | "alerts";

const GLOBAL_RESET_VIEW = { lat: 24, lon: 28, altMeters: 15_800_000 };

function sourceDisplayLabel(id: ImagerySource): string {
  return id === "auto" ? "Smart LOD" : IMAGERY_SOURCE_MAP[id].label;
}

function sourceResolutionLabel(id: ImagerySource): string {
  return id === "auto" ? "LOD cascade" : IMAGERY_SOURCE_MAP[id].resolutionLabel;
}

function modeDisplayLabel(id: UnifiedSpectralMode): string {
  return id === "auto" ? "Best" : SPECTRAL_MODE_MAP[id].shortLabel;
}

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

function positionPopoverFallback(
  popoverEl: HTMLDivElement | null,
  triggerEl: HTMLButtonElement | null,
  align: "start" | "end",
) {
  if (!popoverEl || !triggerEl || typeof window === "undefined") return;
  if (typeof CSS !== "undefined" && typeof CSS.supports === "function" && CSS.supports("position-area", "block-end")) {
    return;
  }
  const rect = triggerEl.getBoundingClientRect();
  popoverEl.style.position = "fixed";
  popoverEl.style.margin = "0";
  popoverEl.style.top = `${Math.round(rect.bottom + 4)}px`;
  if (align === "end") {
    popoverEl.style.left = "auto";
    popoverEl.style.right = `${Math.max(8, Math.round(window.innerWidth - rect.right))}px`;
  } else {
    popoverEl.style.right = "auto";
    popoverEl.style.left = `${Math.max(8, Math.round(rect.left))}px`;
  }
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

  // Popover refs for native Popover API + safe fallback positioning
  const statusBtnRef = useRef<HTMLButtonElement | null>(null);
  const statusPopoverRef = useRef<HTMLDivElement | null>(null);
  const corridorsBtnRef = useRef<HTMLButtonElement | null>(null);
  const corridorsPopoverRef = useRef<HTMLDivElement | null>(null);
  const filterBtnRef = useRef<HTMLButtonElement | null>(null);
  const filterPopoverRef = useRef<HTMLDivElement | null>(null);
  const overlaysBtnRef = useRef<HTMLButtonElement | null>(null);
  const overlaysPopoverRef = useRef<HTMLDivElement | null>(null);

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
    () => atlas?.rois.find((r) => r.roi_id === selectedRoiId) ?? null,
    [atlas, selectedRoiId],
  );
  const selectedSat = useMemo(
    () => tles.find((s) => s.norad_id === selectedNoradId) ?? null,
    [tles, selectedNoradId],
  );

  // Automatic spatial proximity cross-match: USGS M>=4.5 or EONET within < 250 km
  const hazardAlerts = useMemo<HazardRoiAlert[]>(() => {
    if (!atlas || !hazards?.events?.length) return [];
    const alerts: HazardRoiAlert[] = [];
    const watchRois = atlas.rois.filter(
      (r) =>
        r.category === "semiconductor" ||
        r.category === "energy" ||
        r.category === "minerals" ||
        r.category === "chokepoint",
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
    const targets = [
      "roi_hormuz",
      "roi_suez",
      "roi_tsmc_tainan",
      "roi_malacca",
      "roi_escondida_mine",
    ];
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
        // Right drawer is now a docked flex sibling, so <main> resizes cleanly; rightInsetPx = 0.
        setFocusTarget({
          lat: target.lat,
          lon: target.lon,
          bbox: target.bbox,
          altMeters: activeMatch
            ? computeAdaptiveRoiAltMeters(activeMatch)
            : atlasMatch?.default_alt_m ?? 20_000,
          leftInsetPx: 0,
          rightInsetPx: 0,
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
    corridorsPopoverRef.current?.hidePopover?.();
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
    const coords =
      cable.geometry.type === "LineString"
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
        rightInsetPx: 0,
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

  // Debounced URL permalink sync via history.replaceState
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

  // Global keyboard shortcuts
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
      } else if (k === "escape") {
        setMeasureMode(false);
        setShockSimOpen(false);
        setSitrepOpen(false);
      } else if (k === "s") setGlobalSwipe((v) => !v);
      else if (k === "r") {
        setTrackSatNoradId(null);
        handleResetCamera();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [imagerySource, handleResetCamera]);

  const toggleLayer = (key: string) => {
    setEnabledLayers((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const chipCount = bundle?.chips?.total_chips ?? 0;
  const occludedCount = bundle?.chips?.optical_occluded_count ?? 0;
  const activeLayerCount = LAYER_META.filter((l) => enabledLayers[l.key] !== false).length;
  const totalRoiCount = atlas?.count_total ?? rois.length;
  const arcCount = atlas?.edge_count ?? 0;
  const hazardCount = hazards?.count ?? 0;
  const filterSummary =
    activeCategories === "all" ? "All" : `${activeCategories.length} cat`;
  const hasRightInspector = Boolean(selectedRoi || selectedAtlasRoi || selectedSat);

  const filteredWatchlist = useMemo(
    () =>
      [...rois]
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
        }),
    [rois, bundle, filteredSurpriseByRoi, watchlistFilter],
  );

  return (
    <div className="flex h-[100dvh] w-screen flex-col overflow-hidden bg-canvas text-ink">
      {/* Top Header Bar (44px, single row) */}
      <header className="flex h-[44px] shrink-0 items-center justify-between gap-4 border-b border-rule bg-surface px-3.5">
        <div className="flex min-w-0 items-center gap-6">
          <div className="flex shrink-0 items-baseline gap-1.5">
            <span className="text-[13px] font-semibold tracking-[-0.01em] text-ink">
              Neton
            </span>
            <span className="font-mono text-[11px] text-inkSubtle">v7</span>
          </div>

          <nav
            aria-label="Primary views"
            role="tablist"
            className="flex items-center gap-5 overflow-x-auto"
          >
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
                  role="tab"
                  aria-selected={active}
                  onClick={() => setActiveTab(tab.id)}
                  className={`relative flex min-h-[44px] shrink-0 items-center gap-1.5 whitespace-nowrap px-0.5 text-[12px] font-medium transition-colors ${
                    active ? "text-ink" : "text-inkMuted hover:text-ink"
                  }`}
                >
                  <span>{tab.label}</span>
                  {tab.id === "market" && (
                    <span className="font-mono text-[11px] text-inkSubtle">RO</span>
                  )}
                  {active && (
                    <span
                      aria-hidden="true"
                      className="absolute inset-x-0 bottom-0 h-[2px] bg-accent"
                    />
                  )}
                </button>
              );
            })}
          </nav>
        </div>

        <div className="flex shrink-0 items-center gap-2 font-mono text-[11px] tabular-nums">
          <button
            type="button"
            onClick={() => setPaletteOpen(true)}
            className="flex min-h-[28px] items-center gap-1.5 rounded-[2px] border border-ruleCtrl bg-elevated px-2.5 py-1 text-[11px] text-inkSecondary transition-colors hover:border-ruleCtrlHover hover:text-ink"
            title="Jump to ROI, satellite, hazard, or corridor (Cmd/Ctrl+K)"
          >
            <Search className="h-3.5 w-3.5" strokeWidth={1.5} />
            <span>Jump</span>
            <span className="text-inkSubtle">⌘K</span>
          </button>

          <button
            ref={statusBtnRef}
            type="button"
            popoverTarget="neton-status-popover"
            onClick={() =>
              positionPopoverFallback(statusPopoverRef.current, statusBtnRef.current, "end")
            }
            className="flex min-h-[28px] items-center gap-2 rounded-[2px] border border-ruleCtrl bg-elevated px-2.5 py-1 text-[11px] text-inkSecondary transition-colors hover:border-ruleCtrlHover hover:text-ink"
            aria-label="Open telemetry status summary"
          >
            <span
              aria-hidden="true"
              className={`h-[6px] w-[6px] rounded-full ${
                hazardAlerts.length > 0
                  ? "bg-crit"
                  : occludedCount > 0
                    ? "bg-warn"
                    : "bg-ok"
              }`}
            />
            <span className="hidden sm:inline">
              {tles.length}s · {totalRoiCount}R · {arcCount}A
            </span>
            <span className="sm:hidden">Status</span>
            <ChevronDown className="h-3 w-3 text-inkMuted" strokeWidth={1.6} />
          </button>

          {/* Native Popover — full telemetry counts */}
          <div
            ref={statusPopoverRef}
            id="neton-status-popover"
            {...({ popover: "auto" } as React.HTMLAttributes<HTMLDivElement>)}
            className="neton-popover neton-anchored-popover-end w-[240px] rounded-[2px] p-3 font-mono text-[11px]"
          >
            <div className="mb-2 border-b border-rule pb-1.5 font-sans text-[12px] font-medium text-ink">
              Telemetry Status
            </div>
            <dl className="space-y-1.5 tabular-nums">
              <div className="flex items-center justify-between">
                <dt className="text-inkMuted">Satellites</dt>
                <dd className="text-ink">{tles.length} sats</dd>
              </div>
              <div className="flex items-center justify-between">
                <dt className="text-inkMuted">Atlas ROIs</dt>
                <dd className="text-ink">{totalRoiCount} ROIs</dd>
              </div>
              <div className="flex items-center justify-between">
                <dt className="text-inkMuted">Supply arcs</dt>
                <dd className="text-ink">{arcCount} arcs</dd>
              </div>
              <div className="flex items-center justify-between">
                <dt className="text-inkMuted">Active hazards</dt>
                <dd className={hazardAlerts.length > 0 ? "text-crit" : "text-ink"}>
                  {hazardCount} hazards
                </dd>
              </div>
              <div className="flex items-center justify-between">
                <dt className="text-inkMuted">Proximity alerts</dt>
                <dd className={hazardAlerts.length > 0 ? "text-crit" : "text-ok"}>
                  {hazardAlerts.length} (&lt;250 km)
                </dd>
              </div>
              <div className="flex items-center justify-between">
                <dt className="text-inkMuted">Cloud fallbacks</dt>
                <dd className={occludedCount > 0 ? "text-warn" : "text-ok"}>
                  {occludedCount} cloud fb
                </dd>
              </div>
            </dl>
            <div className="mt-2.5 border-t border-rule pt-2 text-[11px] text-inkSubtle">
              {bundle?.manifest
                ? `Updated ${formatRelativeAge(bundle.manifest.generated_at_utc)} ago`
                : "Loading bundle…"}
            </div>
          </div>
        </div>
      </header>

      {/* Main Workspace Row: [Left Rail | Globe Main | Docked Right Inspector] */}
      <div className="relative flex min-h-0 flex-1 overflow-hidden">
        {loading && (
          <div className="flex h-full w-full items-center justify-center font-mono text-[11px] text-inkSubtle">
            Loading Neton v7 bundle…
          </div>
        )}

        {!loading && activeTab === "globe" && (
          <>
            {/* Collapsible Docked Left Rail (280px) */}
            {leftRailOpen ? (
              <aside
                aria-label="Imagery, layers, and watchlist"
                className="neton-panel-contain z-10 flex w-[280px] shrink-0 flex-col overflow-hidden border-r border-rule bg-surface"
              >
                {/* Compact rail header with refresh & collapse outside <summary> */}
                <div className="flex min-h-[36px] shrink-0 items-center justify-between border-b border-rule px-3.5 py-1">
                  <span className="text-[11px] font-medium uppercase tracking-wide text-inkMuted">
                    Controls
                  </span>
                  <div className="flex items-center gap-1">
                    <button
                      type="button"
                      onClick={() => setRefreshNonce((n) => n + 1)}
                      aria-label="Refresh global layers"
                      title="Refresh global rolling imagery"
                      className="rounded-[2px] border border-transparent p-1 text-inkMuted transition-colors hover:border-ruleCtrl hover:text-ink"
                    >
                      <RefreshCw
                        className={`h-3.5 w-3.5 ${gibsStatus.loading ? "text-accent" : ""}`}
                        strokeWidth={1.5}
                      />
                    </button>
                    <button
                      type="button"
                      onClick={() => setLeftRailOpen(false)}
                      aria-label="Collapse sidebar"
                      title="Collapse sidebar"
                      className="rounded-[2px] border border-transparent p-1 text-inkMuted transition-colors hover:border-ruleCtrl hover:text-ink"
                    >
                      <PanelLeftClose className="h-3.5 w-3.5" strokeWidth={1.5} />
                    </button>
                  </div>
                </div>

                {/* Section 1: Imagery & Bands (default CLOSED) */}
                <details className="neton-accordion shrink-0 border-b border-rule px-3.5">
                  <summary className="py-1.5 text-[12px] font-medium text-ink">
                    <span className="flex min-w-0 flex-1 items-center justify-between gap-2">
                      <span>Imagery</span>
                      <span className="neton-truncate font-mono text-[11px] font-normal text-inkMuted">
                        {sourceDisplayLabel(imagerySource)} / {modeDisplayLabel(spectralMode)}
                      </span>
                    </span>
                  </summary>

                  <div className="space-y-2.5 pb-3 pt-1">
                    {/* Feed selector */}
                    <div>
                      <div className="mb-1 flex items-center justify-between">
                        <span className="text-[11px] font-medium text-inkMuted">Feed</span>
                        <span className="font-mono text-[11px] text-inkSecondary">
                          {sourceResolutionLabel(imagerySource)}
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-1 font-mono text-[11px]">
                        {IMAGERY_SOURCES.map((src) => {
                          const active = imagerySource === src.id;
                          return (
                            <button
                              key={src.id}
                              type="button"
                              aria-pressed={active}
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
                              className={`min-h-[26px] rounded-[2px] border px-1.5 py-0.5 transition-colors ${
                                active
                                  ? "border-accent bg-accent/20 text-ink"
                                  : "border-rule bg-canvas text-inkMuted hover:border-ruleCtrl hover:text-ink"
                              }`}
                            >
                              {sourceDisplayLabel(src.id)}
                            </button>
                          );
                        })}
                      </div>
                      {imagerySource === "esri" && (
                        <div className="mt-2 flex items-center justify-between font-mono text-[11px]">
                          <span className="text-inkMuted">Anomaly layer</span>
                          <button
                            type="button"
                            aria-pressed={changeOverlay}
                            onClick={() => setChangeOverlay((v) => !v)}
                            title="Overlay only anomalous R2 DIFF pixels and FIRMS detections over Esri World Imagery"
                            className={`rounded-[2px] border px-2 py-0.5 transition-colors ${
                              changeOverlay
                                ? "border-accent bg-accent/20 text-ink"
                                : "border-ruleCtrl text-inkSecondary hover:border-ruleCtrlHover hover:text-ink"
                            }`}
                          >
                            {changeOverlay ? "Change: on" : "Change overlay"}
                          </button>
                        </div>
                      )}
                    </div>

                    {/* Band selector */}
                    <div>
                      <div className="mb-1 flex items-center justify-between">
                        <span className="text-[11px] font-medium text-inkMuted">Band</span>
                        <span
                          className={`font-mono text-[11px] ${
                            activeModeSpec.scope === "global"
                              ? "text-accent"
                              : activeModeSpec.scope === "rois"
                                ? "text-warn"
                                : "text-inkSubtle"
                          }`}
                        >
                          {activeModeSpec.scopeLabel}
                        </span>
                      </div>
                      <div className="grid grid-cols-4 gap-1 font-mono text-[11px]">
                        {SPECTRAL_MODES.filter((m) => m.id !== "base").map((m) => {
                          const supported = isModeSupportedBySource(imagerySource, m.id);
                          const active = spectralMode === m.id && supported;
                          return (
                            <button
                              key={m.id}
                              type="button"
                              aria-pressed={active}
                              disabled={!supported}
                              title={
                                supported
                                  ? m.availableHint
                                  : `${m.label} unavailable on ${sourceDisplayLabel(imagerySource)}. ${m.availableHint}`
                              }
                              onClick={() => {
                                setSpectralMode(m.id);
                                if (!m.gibs) setGlobalSwipe(false);
                              }}
                              className={`min-h-[26px] rounded-[2px] border px-1 py-0.5 text-center transition-colors ${
                                !supported
                                  ? "cursor-not-allowed border-ruleSubtle text-inkSubtle/45"
                                  : active
                                    ? "border-accent bg-accent/20 text-ink"
                                    : "border-rule bg-canvas text-inkMuted hover:border-ruleCtrl hover:text-ink"
                              }`}
                            >
                              {modeDisplayLabel(m.id)}
                            </button>
                          );
                        })}
                      </div>
                    </div>

                    {/* Opacity slider */}
                    <div className="flex items-center gap-2.5">
                      <label htmlFor="neton-opacity-slider" className="text-[11px] text-inkMuted">
                        Opacity
                      </label>
                      <input
                        id="neton-opacity-slider"
                        type="range"
                        min={0}
                        max={100}
                        value={Math.round(chipOpacity * 100)}
                        onChange={(e) => setChipOpacity(Number(e.target.value) / 100)}
                        aria-label="Imagery overlay opacity"
                        className="neton-slider flex-1"
                      />
                      <span className="w-9 text-right font-mono text-[11px] tabular-nums text-inkSecondary">
                        {Math.round(chipOpacity * 100)}%
                      </span>
                    </div>

                    {/* Priority Policy */}
                    <div className="flex items-center justify-between gap-2 font-mono text-[11px]">
                      <span className="text-inkMuted">Priority</span>
                      <div className="flex items-center gap-1.5" role="group" aria-label="Layer priority">
                        <button
                          type="button"
                          aria-pressed={layerPriority === "newest"}
                          onClick={() => setLayerPriority("newest")}
                          className={`rounded-[2px] border px-2 py-0.5 transition-colors ${
                            layerPriority === "newest"
                              ? "border-accent bg-accent/20 text-ink"
                              : "border-rule text-inkMuted hover:border-ruleCtrl hover:text-ink"
                          }`}
                        >
                          Newest
                        </button>
                        <button
                          type="button"
                          aria-pressed={layerPriority === "detail"}
                          onClick={() => setLayerPriority("detail")}
                          className={`rounded-[2px] border px-2 py-0.5 transition-colors ${
                            layerPriority === "detail"
                              ? "border-accent bg-accent/20 text-ink"
                              : "border-rule text-inkMuted hover:border-ruleCtrl hover:text-ink"
                          }`}
                        >
                          Detail
                        </button>
                      </div>
                    </div>

                    {/* Display options row */}
                    <div className="flex flex-wrap items-center gap-1.5 font-mono text-[11px]">
                      <button
                        type="button"
                        aria-pressed={globalSwipe}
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
                        className={`min-h-[26px] rounded-[2px] border px-2 py-0.5 transition-colors ${
                          globalSwipe
                            ? "border-accent bg-accent/20 text-ink"
                            : "border-ruleCtrl bg-canvas text-inkSecondary hover:border-ruleCtrlHover hover:text-ink"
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
                        aria-pressed={measureMode}
                        onClick={() => setMeasureMode((v) => !v)}
                        title="Measure geodesic distance between 2 clicks (shortcut D)"
                        className={`flex min-h-[26px] items-center gap-1 rounded-[2px] border px-2 py-0.5 transition-colors ${
                          measureMode
                            ? "border-accent bg-accent/20 text-ink"
                            : "border-ruleCtrl bg-canvas text-inkSecondary hover:border-ruleCtrlHover hover:text-ink"
                        }`}
                      >
                        <Ruler className="h-3 w-3" strokeWidth={1.5} />
                        <span>{measureMode ? "Measuring" : "Measure"}</span>
                      </button>
                      {imagerySource === "auto" && (
                        <button
                          type="button"
                          aria-pressed={hiResEnabled}
                          onClick={() => setHiResEnabled((v) => !v)}
                          title="Stream 10m–30m Sentinel-2 / Sentinel-1 / Landsat from Microsoft Planetary Computer when zoomed < 220 km"
                          className={`min-h-[26px] rounded-[2px] border px-2 py-0.5 transition-colors ${
                            hiResEnabled
                              ? "border-accent bg-accent/20 text-ink"
                              : "border-ruleCtrl bg-canvas text-inkSecondary hover:border-ruleCtrlHover hover:text-ink"
                          }`}
                        >
                          {hiResEnabled ? "10m: on" : "10m zoom"}
                        </button>
                      )}
                      {(hiResEnabled || imagerySource === "s2" || imagerySource === "landsat") && (
                        <button
                          type="button"
                          aria-pressed={hideMpcClouds}
                          onClick={() => setHideMpcClouds((v) => !v)}
                          title="Hide cloudy MPC scenes (>25% cloud) and show Esri base instead"
                          className={`min-h-[26px] rounded-[2px] border px-2 py-0.5 transition-colors ${
                            hideMpcClouds
                              ? "border-warn bg-elevated text-warn"
                              : "border-ruleCtrl bg-canvas text-inkSecondary hover:border-ruleCtrlHover hover:text-ink"
                          }`}
                        >
                          {hideMpcClouds ? "Esri base" : "Hide clouds"}
                        </button>
                      )}
                      <button
                        type="button"
                        aria-pressed={showAllChips}
                        onClick={() => setShowAllChips((v) => !v)}
                        title="Show all R2 raster chips simultaneously instead of selected ROI only"
                        className={`min-h-[26px] rounded-[2px] border px-2 py-0.5 transition-colors ${
                          showAllChips
                            ? "border-accent bg-accent/20 text-ink"
                            : "border-ruleCtrl bg-canvas text-inkSecondary hover:border-ruleCtrlHover hover:text-ink"
                        }`}
                      >
                        {showAllChips ? "All chips: on" : "All chips"}
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          setAutoRefreshMin((m) => (m === 30 ? 15 : m === 15 ? 0 : 30))
                        }
                        title="Cycle background sync interval for live GIBS layers"
                        className="min-h-[26px] rounded-[2px] border border-ruleCtrl bg-canvas px-2 py-0.5 text-inkSecondary transition-colors hover:border-ruleCtrlHover hover:text-ink"
                      >
                        {autoRefreshMin === 0 ? "Sync: off" : `Sync: ${autoRefreshMin}m`}
                      </button>
                    </div>

                    {/* Cross-source Swipe picker when active */}
                    {globalSwipe &&
                      imagerySource !== "auto" &&
                      imagerySource !== "gibs" &&
                      imagerySource !== "r2" && (
                        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-ruleSubtle pt-2 font-mono text-[11px]">
                          <span className="text-inkMuted">Compare</span>
                          <div className="flex flex-wrap items-center gap-1.5">
                            {(["esri", "gibs", "s2", "s1", "landsat"] as ImagerySource[])
                              .filter((s) => s !== imagerySource)
                              .map((s) => (
                                <button
                                  key={s}
                                  type="button"
                                  aria-pressed={compareSource === s}
                                  onClick={() => setCompareSource(s)}
                                  className={`rounded-[2px] border px-1.5 py-0.5 ${
                                    compareSource === s
                                      ? "border-accent bg-accent/20 text-ink"
                                      : "border-rule text-inkMuted hover:text-ink"
                                  }`}
                                >
                                  {sourceDisplayLabel(s)}
                                </button>
                              ))}
                          </div>
                        </div>
                      )}

                    {/* Concise provenance lines */}
                    <div className="space-y-0.5 border-t border-ruleSubtle pt-2 font-mono text-[11px] tabular-nums text-inkSubtle">
                      {imagerySource === "esri" ? (
                        <div className="neton-truncate">
                          {changeOverlay
                            ? "Esri static ≤1m · DIFF + FIRMS"
                            : "Esri World Imagery (≤1m)"}
                        </div>
                      ) : imagerySource === "s2" ||
                        imagerySource === "s1" ||
                        imagerySource === "landsat" ? (
                        <div className="neton-truncate text-accent">
                          {gibsStatus.hiResInfo ??
                            `${sourceDisplayLabel(imagerySource)} (${sourceResolutionLabel(imagerySource)})`}
                        </div>
                      ) : imagerySource === "gibs" ? (
                        <div className="neton-truncate">
                          GIBS NRT · {gibsStatus.effectiveDate ?? "…"}
                        </div>
                      ) : imagerySource === "r2" ? (
                        <div className="neton-truncate text-accent">
                          R2 SHA-256 · {mosaicStats.rendered}/{mosaicStats.total} chips
                        </div>
                      ) : activeModeSpec.gibs ? (
                        <div className="neton-truncate">
                          {gibsStatus.staticBaseActive
                            ? "Static base (Esri · GIBS faded)"
                            : `GIBS NRT · ${gibsStatus.effectiveDate ?? "…"}`}
                        </div>
                      ) : (
                        <div className="neton-truncate text-warn">
                          {activeModeSpec.scope === "hires"
                            ? "Enable 10m zoom or pin S2/S1/Landsat"
                            : "No global feed · ROIs only"}
                        </div>
                      )}
                      {imagerySource === "auto" && gibsStatus.hiResInfo && (
                        <div className="neton-truncate text-accent">{gibsStatus.hiResInfo}</div>
                      )}
                      {(imagerySource === "auto" || (imagerySource === "esri" && changeOverlay)) && (
                        <div className="neton-truncate">
                          R2 SHA-256 · {mosaicStats.rendered}/{mosaicStats.total} chips
                        </div>
                      )}
                    </div>
                  </div>
                </details>

                {/* Section 2: Map Layers (default CLOSED) */}
                <details className="neton-accordion shrink-0 border-b border-rule px-3.5">
                  <summary className="py-1.5 text-[12px] font-medium text-ink">
                    <span className="flex min-w-0 flex-1 items-center justify-between gap-2">
                      <span>Map Layers</span>
                      <span className="font-mono text-[11px] font-normal tabular-nums text-inkMuted">
                        {activeLayerCount}/{LAYER_META.length}
                      </span>
                    </span>
                  </summary>

                  <div className="pb-3 pt-1">
                    <div className="mb-2 flex items-center justify-between">
                      <span className="text-[11px] text-inkMuted">Node coloring</span>
                      <button
                        type="button"
                        onClick={() =>
                          setRoiColorMode((m) => (m === "surprise" ? "countdown" : "surprise"))
                        }
                        className="rounded-[2px] border border-ruleCtrl bg-canvas px-2 py-0.5 font-mono text-[11px] text-accent transition-colors hover:border-ruleCtrlHover hover:text-ink"
                      >
                        {roiColorMode === "surprise" ? "By surprise" : "By overpass"}
                      </button>
                    </div>
                    <div className="space-y-1">
                      {LAYER_META.map((layer) => {
                        const snap = bundle?.layers?.layers?.[layer.key];
                        const on = enabledLayers[layer.key] !== false;
                        const statusText = snap
                          ? snap.status === "OK"
                            ? `${snap.item_count} OK`
                            : snap.status === "AUTH_REQUIRED"
                              ? "key"
                              : "off"
                          : layer.key === "chips"
                            ? `${chipCount}`
                            : layer.key === "vision" && bundle?.visionSummary
                              ? `${bundle.visionSummary.detections_count}`
                              : on
                                ? "on"
                                : "off";
                        const statusCls = snap
                          ? snap.status === "OK"
                            ? "text-inkMuted"
                            : snap.status === "AUTH_REQUIRED"
                              ? "text-warn"
                              : "text-crit"
                          : "text-inkMuted";

                        return (
                          <label
                            key={layer.key}
                            className="flex cursor-pointer items-center justify-between gap-2 rounded-[2px] px-1.5 py-1 transition-colors hover:bg-elevated"
                          >
                            <span className="flex min-w-0 items-center gap-2">
                              <input
                                type="checkbox"
                                checked={on}
                                onChange={() => toggleLayer(layer.key)}
                                className="neton-switch"
                              />
                              <span
                                aria-hidden="true"
                                className="h-[6px] w-[6px] shrink-0 rounded-full"
                                style={{
                                  backgroundColor: on ? layer.dot : "#4B5563",
                                }}
                              />
                              <span
                                className={`neton-truncate text-[12px] ${
                                  on ? "text-ink" : "text-inkSubtle"
                                }`}
                              >
                                {layer.label}
                              </span>
                            </span>
                            <span
                              className={`shrink-0 font-mono text-[11px] tabular-nums ${statusCls}`}
                            >
                              {statusText}
                            </span>
                          </label>
                        );
                      })}
                    </div>
                  </div>
                </details>

                {/* Hero Section: Watchlist (flex-1, >= 400px vertical space at 1440x900) */}
                <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
                  <div className="shrink-0 border-b border-rule px-3.5 pb-0 pt-2.5">
                    <div className="flex items-center justify-between">
                      <span className="text-[12px] font-semibold text-ink">Watchlist</span>
                      <span className="font-mono text-[11px] tabular-nums text-inkMuted">
                        {filteredWatchlist.length}/{rois.length}
                      </span>
                    </div>
                    <div
                      role="tablist"
                      aria-label="Watchlist filter"
                      className="mt-2 flex items-center gap-3.5 font-mono text-[11px]"
                    >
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
                            role="tab"
                            aria-selected={active}
                            onClick={() => setWatchlistFilter(f.id)}
                            className={`relative pb-2 transition-colors ${
                              active ? "text-ink" : "text-inkMuted hover:text-ink"
                            }`}
                          >
                            {f.label}
                            {active && (
                              <span
                                aria-hidden="true"
                                className="absolute inset-x-0 bottom-0 h-[2px] bg-accent"
                              />
                            )}
                          </button>
                        );
                      })}
                    </div>
                  </div>

                  <div className="neton-scroller neton-scroll-shadows min-h-0 flex-1 overflow-y-auto">
                    <div className="divide-y divide-ruleSubtle">
                      {filteredWatchlist.map((roi) => {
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
                              : "text-inkSubtle";
                        const dotColor =
                          nu !== null && nu >= 2
                            ? "#D4726A"
                            : nu !== null && nu >= 1
                              ? "#CFA45E"
                              : hasPair
                                ? isOccluded
                                  ? "#CFA45E"
                                  : "#74AE82"
                                : "#4B5563";

                        return (
                          <button
                            key={roi.roi_id}
                            type="button"
                            onClick={() => handleSelectRoi(roi.roi_id)}
                            title={roi.name}
                            className={`relative flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left transition-colors ${
                              isSel ? "bg-elevated" : "hover:bg-elevated/60"
                            }`}
                          >
                            {isSel && (
                              <span
                                aria-hidden="true"
                                className="absolute inset-y-0 left-0 w-[2px] bg-accent"
                              />
                            )}
                            <div className="min-w-0">
                              <div className="flex items-center gap-2">
                                <span
                                  aria-hidden="true"
                                  className="h-[6px] w-[6px] shrink-0 rounded-full"
                                  style={{ backgroundColor: dotColor }}
                                />
                                <span className="neton-truncate text-[12px] font-medium text-ink">
                                  {roi.name}
                                </span>
                              </div>
                              <div className="neton-truncate mt-0.5 pl-[14px] font-mono text-[11px] text-inkSubtle">
                                {roi.country} · {roi.category.replace("_", " ")}
                              </div>
                            </div>
                            <div className="flex shrink-0 items-center gap-2 font-mono text-[11px] tabular-nums">
                              <span className={tagColor}>{tag}</span>
                              <span
                                className={`w-7 text-right ${
                                  nu !== null && nu >= 2
                                    ? "text-crit"
                                    : nu !== null && nu >= 1
                                      ? "text-warn"
                                      : nu !== null
                                        ? "text-ink"
                                        : "text-inkSubtle"
                                }`}
                              >
                                {nu !== null ? nu.toFixed(1) : "—"}
                              </span>
                            </div>
                          </button>
                        );
                      })}
                      {filteredWatchlist.length === 0 && (
                        <div className="px-4 py-6 text-center text-[12px] text-inkSubtle">
                          No ROIs match the current filter.
                        </div>
                      )}
                    </div>
                  </div>
                </div>

                {whatIfResult && (
                  <div className="shrink-0 border-t border-rule bg-elevated px-3.5 py-2 text-[11px]">
                    <div className="flex items-center justify-between">
                      <span className="font-medium text-crit">Shock simulation active</span>
                      <button
                        type="button"
                        onClick={() => setWhatIfResult(null)}
                        className="font-mono text-[11px] text-inkSecondary hover:text-ink"
                      >
                        Clear
                      </button>
                    </div>
                    <div className="neton-truncate mt-0.5 font-mono text-[11px] tabular-nums text-inkMuted">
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
                className="absolute left-3 top-14 z-20 flex min-h-[30px] items-center gap-1.5 rounded-[2px] border border-ruleCtrl bg-surface px-2.5 py-1 text-[11px] text-inkSecondary transition-colors hover:border-ruleCtrlHover hover:text-ink"
              >
                <PanelLeftOpen className="h-3.5 w-3.5" strokeWidth={1.5} />
                <span>Controls</span>
              </button>
            )}

            {/* Center Full-Bleed 3D Orbital Globe */}
            <main className="neton-globe-stage relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
              {/* Single-row compact floating Map Toolbar */}
              <div
                role="toolbar"
                aria-label="Map controls"
                className="pointer-events-none absolute left-3 right-3 top-2.5 z-20 flex flex-nowrap items-center justify-between gap-2"
              >
                {/* Left toolbar group: Corridors & Category Filter popovers */}
                <div className="pointer-events-auto flex shrink-0 items-center gap-1 rounded-[2px] border border-rule bg-surface px-1.5 py-1">
                  <button
                    ref={corridorsBtnRef}
                    type="button"
                    popoverTarget="neton-corridors-popover"
                    onClick={() =>
                      positionPopoverFallback(
                        corridorsPopoverRef.current,
                        corridorsBtnRef.current,
                        "start",
                      )
                    }
                    aria-label="Strategic corridors"
                    title="Jump to strategic corridor"
                    className="flex min-h-[26px] items-center gap-1.5 whitespace-nowrap rounded-[2px] px-2 py-0.5 font-mono text-[11px] text-inkSecondary transition-colors hover:bg-elevated hover:text-ink"
                  >
                    <Compass className="h-3.5 w-3.5 text-inkMuted" strokeWidth={1.5} />
                    <span className="neton-tb-label">Corridors</span>
                    <ChevronDown className="h-3 w-3 text-inkMuted" strokeWidth={1.6} />
                  </button>

                  <span aria-hidden="true" className="h-4 w-px bg-rule" />

                  <button
                    ref={filterBtnRef}
                    type="button"
                    popoverTarget="neton-filter-popover"
                    onClick={() =>
                      positionPopoverFallback(
                        filterPopoverRef.current,
                        filterBtnRef.current,
                        "start",
                      )
                    }
                    aria-label={`Filter categories (${filterSummary})`}
                    title={`Filter categories: ${filterSummary}`}
                    className={`flex min-h-[26px] items-center gap-1.5 whitespace-nowrap rounded-[2px] px-2 py-0.5 font-mono text-[11px] transition-colors hover:bg-elevated ${
                      activeCategories !== "all"
                        ? "bg-accent/20 text-ink"
                        : "text-inkSecondary hover:text-ink"
                    }`}
                  >
                    <Filter className="h-3.5 w-3.5 text-inkMuted" strokeWidth={1.5} />
                    <span className="neton-tb-label">Filter: {filterSummary}</span>
                    <ChevronDown className="h-3 w-3 text-inkMuted" strokeWidth={1.6} />
                  </button>
                </div>

                {/* Right toolbar group: Projection + Overlays popover + Shock + Sitrep */}
                <div className="pointer-events-auto flex shrink-0 items-center gap-1 rounded-[2px] border border-rule bg-surface px-1.5 py-1 font-mono text-[11px]">
                  <div
                    role="group"
                    aria-label="Map projection"
                    className="flex items-center gap-0.5"
                  >
                    {(["3d", "columbus", "2d"] as GlobeProjectionMode[]).map((mode) => {
                      const active = projectionMode === mode;
                      return (
                        <button
                          key={mode}
                          type="button"
                          aria-pressed={active}
                          onClick={() => setProjectionMode(mode)}
                          className={`min-h-[26px] whitespace-nowrap rounded-[2px] px-2 py-0.5 transition-colors ${
                            active
                              ? "bg-accent/20 text-ink"
                              : "text-inkMuted hover:bg-elevated hover:text-ink"
                          }`}
                        >
                          {mode === "3d" ? "3D" : mode === "columbus" ? "2.5D" : "2D"}
                        </button>
                      );
                    })}
                  </div>

                  <span aria-hidden="true" className="h-4 w-px bg-rule" />

                  <button
                    ref={overlaysBtnRef}
                    type="button"
                    popoverTarget="neton-overlays-popover"
                    onClick={() =>
                      positionPopoverFallback(
                        overlaysPopoverRef.current,
                        overlaysBtnRef.current,
                        "end",
                      )
                    }
                    aria-label="Map overlays"
                    title="Overlays, arcs, terminator, cables & hazards"
                    className="flex min-h-[26px] items-center gap-1.5 whitespace-nowrap rounded-[2px] px-2 py-0.5 text-inkSecondary transition-colors hover:bg-elevated hover:text-ink"
                  >
                    <SlidersHorizontal className="h-3.5 w-3.5 text-inkMuted" strokeWidth={1.5} />
                    <span className="neton-tb-label">Overlays</span>
                    <ChevronDown className="h-3 w-3 text-inkMuted" strokeWidth={1.6} />
                  </button>

                  <span aria-hidden="true" className="h-4 w-px bg-rule" />

                  <button
                    type="button"
                    aria-pressed={shockSimOpen}
                    onClick={() => {
                      setShockSimOpen((v) => !v);
                      setSelectedRoiId(null);
                      setSelectedNoradId(null);
                    }}
                    className={`flex min-h-[26px] items-center gap-1 whitespace-nowrap rounded-[2px] px-2 py-0.5 transition-colors ${
                      shockSimOpen || atlasShock
                        ? "bg-crit/20 text-crit"
                        : "text-inkSecondary hover:bg-elevated hover:text-ink"
                    }`}
                    aria-label="What-If Shock Simulator"
                    title="Interactive What-If Shock Simulator (W)"
                  >
                    <Zap className="h-3.5 w-3.5" strokeWidth={1.5} />
                    <span className="neton-tb-label">Shock</span>
                  </button>

                  <button
                    type="button"
                    aria-pressed={sitrepOpen}
                    onClick={() => setSitrepOpen((v) => !v)}
                    className={`flex min-h-[26px] items-center gap-1.5 whitespace-nowrap rounded-[2px] px-2 py-0.5 transition-colors ${
                      sitrepOpen
                        ? "bg-ok/20 text-ok"
                        : "text-inkSecondary hover:bg-elevated hover:text-ink"
                    }`}
                    aria-label={`Live Sitrep (${hazardAlerts.length} proximity alerts)`}
                    title="Live Sitrep Feed & Proximity Alerts"
                  >
                    <Radio className="h-3.5 w-3.5" strokeWidth={1.5} />
                    <span className="neton-tb-label">Sitrep</span>
                    {hazardAlerts.length > 0 && (
                      <span className="rounded-[2px] bg-crit px-1.5 py-0 font-mono text-[11px] font-semibold tabular-nums text-canvas">
                        {hazardAlerts.length}
                      </span>
                    )}
                  </button>
                </div>
              </div>

              {/* Popover: Corridors */}
              <div
                ref={corridorsPopoverRef}
                id="neton-corridors-popover"
                {...({ popover: "auto" } as React.HTMLAttributes<HTMLDivElement>)}
                className="neton-popover neton-anchored-popover w-[264px] rounded-[2px] p-1.5"
              >
                <div className="px-2 py-1 text-[11px] font-medium uppercase tracking-wide text-inkMuted">
                  Strategic Corridors
                </div>
                <div className="space-y-0.5">
                  {CORRIDOR_BOOKMARKS.map((c) => (
                    <button
                      key={c.id}
                      type="button"
                      onClick={() => handleSelectCorridor(c)}
                      className="block w-full rounded-[2px] px-2 py-1.5 text-left transition-colors hover:bg-elevated"
                    >
                      <div className="text-[12px] font-medium text-ink">{c.label}</div>
                      <div className="mt-0.5 text-[11px] text-inkSubtle">{c.description}</div>
                    </button>
                  ))}
                </div>
              </div>

              {/* Popover: Category Filter */}
              <div
                ref={filterPopoverRef}
                id="neton-filter-popover"
                {...({ popover: "auto" } as React.HTMLAttributes<HTMLDivElement>)}
                className="neton-popover neton-anchored-popover w-[248px] rounded-[2px] p-2"
              >
                <div className="mb-1.5 flex items-center justify-between px-1">
                  <span className="text-[11px] font-medium uppercase tracking-wide text-inkMuted">
                    Atlas Categories
                  </span>
                  <button
                    type="button"
                    onClick={() => setActiveCategories("all")}
                    className={`rounded-[2px] border px-1.5 py-0.5 font-mono text-[11px] ${
                      activeCategories === "all"
                        ? "border-accent bg-accent/20 text-ink"
                        : "border-ruleCtrl text-inkSecondary hover:text-ink"
                    }`}
                  >
                    All
                  </button>
                </div>
                <div className="space-y-0.5">
                  {ATLAS_CATEGORY_ORDER.map((cat) => {
                    const meta = ATLAS_CATEGORY_META[cat];
                    const checked =
                      activeCategories === "all" ? false : activeCategories.includes(cat);
                    return (
                      <label
                        key={cat}
                        className="flex cursor-pointer items-center gap-2 rounded-[2px] px-1.5 py-1.5 transition-colors hover:bg-elevated"
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() =>
                            setActiveCategories((prev) => {
                              if (prev === "all") return [cat];
                              if (prev.includes(cat)) {
                                const next = prev.filter((x) => x !== cat);
                                return next.length === 0 ? "all" : next;
                              }
                              return [...prev, cat];
                            })
                          }
                          className="h-3.5 w-3.5 rounded-[2px] border border-ruleCtrl bg-canvas accent-[#74A6CF]"
                        />
                        <span
                          aria-hidden="true"
                          className="h-2 w-2 shrink-0 rounded-full"
                          style={{ backgroundColor: meta.color }}
                        />
                        <span className="text-[12px] text-ink">{meta.label}</span>
                      </label>
                    );
                  })}
                </div>
              </div>

              {/* Popover: Overlays & Arcs */}
              <div
                ref={overlaysPopoverRef}
                id="neton-overlays-popover"
                {...({ popover: "auto" } as React.HTMLAttributes<HTMLDivElement>)}
                className="neton-popover neton-anchored-popover-end w-[264px] space-y-2.5 rounded-[2px] p-3"
              >
                <div className="flex items-center justify-between gap-2 border-b border-rule pb-2">
                  <span className="flex items-center gap-1.5 text-[11px] font-medium uppercase tracking-wide text-inkMuted">
                    <Layers className="h-3.5 w-3.5" strokeWidth={1.5} />
                    <span>Map Overlays</span>
                  </span>
                  <div className="flex items-center gap-1 font-mono text-[11px]">
                    <button
                      type="button"
                      aria-pressed={arcMode === "global"}
                      onClick={() => setArcMode("global")}
                      className={`rounded-[2px] border px-1.5 py-0.5 ${
                        arcMode === "global"
                          ? "border-accent bg-accent/20 text-ink"
                          : "border-rule text-inkMuted hover:text-ink"
                      }`}
                    >
                      Global Net
                    </button>
                    <button
                      type="button"
                      aria-pressed={arcMode === "focused"}
                      onClick={() => setArcMode("focused")}
                      className={`rounded-[2px] border px-1.5 py-0.5 ${
                        arcMode === "focused"
                          ? "border-accent bg-accent/20 text-ink"
                          : "border-rule text-inkMuted hover:text-ink"
                      }`}
                    >
                      Focused
                    </button>
                  </div>
                </div>

                <div className="space-y-1.5">
                  <label className="flex cursor-pointer items-center justify-between gap-2 rounded-[2px] px-1 py-1 hover:bg-elevated">
                    <span className="text-[12px] text-ink">Flow dashes on arcs</span>
                    <input
                      type="checkbox"
                      checked={animateFlow}
                      onChange={() => setAnimateFlow((v) => !v)}
                      className="neton-switch"
                    />
                  </label>
                  <label className="flex cursor-pointer items-center justify-between gap-2 rounded-[2px] px-1 py-1 hover:bg-elevated">
                    <span className="text-[12px] text-ink">
                      Terminator <span className="font-mono text-[11px] text-inkSubtle">(T)</span>
                    </span>
                    <input
                      type="checkbox"
                      checked={showTerminator}
                      onChange={() => setShowTerminator((v) => !v)}
                      className="neton-switch"
                    />
                  </label>
                  <label className="flex cursor-pointer items-center justify-between gap-2 rounded-[2px] px-1 py-1 hover:bg-elevated">
                    <span className="text-[12px] text-ink">
                      Subsea Cables <span className="font-mono text-[11px] text-inkSubtle">(K)</span>
                    </span>
                    <input
                      type="checkbox"
                      checked={showSubsea}
                      onChange={() => setShowSubsea((v) => !v)}
                      className="neton-switch"
                    />
                  </label>
                  <label className="flex cursor-pointer items-center justify-between gap-2 rounded-[2px] px-1 py-1 hover:bg-elevated">
                    <span className="text-[12px] text-ink">
                      Hazards{" "}
                      <span className="font-mono text-[11px] tabular-nums text-inkMuted">
                        ({hazardCount})
                      </span>
                    </span>
                    <input
                      type="checkbox"
                      checked={showHazards}
                      onChange={() => setShowHazards((v) => !v)}
                      className="neton-switch"
                    />
                  </label>
                </div>

                <div className="border-t border-rule pt-2">
                  <label
                    htmlFor="neton-arc-channel-select"
                    className="mb-1 block text-[11px] font-medium text-inkMuted"
                  >
                    Arc channel
                  </label>
                  <select
                    id="neton-arc-channel-select"
                    value={activeChannel}
                    onChange={(e) => setActiveChannel(e.target.value as AtlasChannel | "all")}
                    className="w-full rounded-[2px] border border-ruleCtrl bg-canvas px-2 py-1.5 font-mono text-[11px] text-ink focus:border-accent focus:outline-none"
                  >
                    <option value="all">All channels</option>
                    <option value="supply_volume">Supply volume</option>
                    <option value="input_cost">Input cost</option>
                    <option value="revenue_demand">Revenue / demand</option>
                    <option value="regulatory_access">Regulatory access</option>
                    <option value="liquidity_funding">Liquidity / funding</option>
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

            {/* Right Contextual Inspector Drawer — DOCKED flex sibling (never overlaps <main> or telemetry) */}
            {hasRightInspector && (
              <aside
                aria-label="Contextual inspector"
                className="neton-panel-contain flex h-full w-[388px] shrink-0 flex-col overflow-hidden border-l border-rule bg-surface xl:w-[440px]"
              >
                {selectedRoi && (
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
                )}

                {!selectedRoi && selectedAtlasRoi && atlas && (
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
                )}

                {!selectedRoi && !selectedAtlasRoi && selectedSat && (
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
                )}
              </aside>
            )}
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
          <div className="flex h-full w-full items-center justify-center font-mono text-[11px] text-inkSubtle">
            Causal graph unavailable ({formatUtcShort(bundle?.manifest?.generated_at_utc)}).
          </div>
        )}

        {!loading && activeTab === "health" && (
          <div className="neton-scroller h-full w-full overflow-y-auto">
            <SensorHealthPanel
              health={bundle?.health ?? null}
              surprise={bundle?.surprise ?? null}
              manifest={bundle?.manifest ?? null}
            />
          </div>
        )}

        {!loading && activeTab === "market" && (
          <div className="neton-scroller h-full w-full overflow-y-auto">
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
