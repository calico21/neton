"use client";

import dynamic from "next/dynamic";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  BarChart2,
  Columns2,
  Globe,
  Layers,
  Network,
  RotateCcw,
  Ruler,
  Search,
  Settings,
  X,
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
import type {
  OrbitalGlobeFocusTarget,
  OrbitalGlobeProps,
} from "@/components/globe/OrbitalGlobe";
import { NetonLogo } from "@/components/NetonLogo";
import { StarfieldBackdrop } from "@/components/StarfieldBackdrop";
import {
  RoiHeroCard,
  type HeroRoiLike,
  type HeroSensorMode,
} from "@/components/inspector/RoiHeroCard";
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

interface TileStats {
  ok: number;
  err: number;
  avgMs: number;
}

type ExtendedOrbitalGlobeProps = OrbitalGlobeProps & {
  showCorridorMesh?: boolean;
  showAllSatellites?: boolean;
  onTileStatsChange?: (stats: TileStats) => void;
  hideChromeReadouts?: boolean;
};

const OrbitalGlobe = dynamic<ExtendedOrbitalGlobeProps>(
  () =>
    import("@/components/globe/OrbitalGlobe").then(
      (m) => m.OrbitalGlobe as React.ComponentType<ExtendedOrbitalGlobeProps>,
    ),
  {
    ssr: false,
    loading: () => (
      <div className="neton-starfield flex h-full w-full items-center justify-center text-[12px] text-[#8E949E]">
        Initializing orbital engine…
      </div>
    ),
  },
);

type ActiveTab = "globe" | "graph" | "health" | "market";
type RailPopover = null | "watchlist" | "market" | "layers" | "settings";
type AutoRefreshMinutes = 0 | 15 | 30;

const DEFAULT_HERO_ROI_ID = "roi_rotterdam_approach";
const GLOBAL_RESET_VIEW = { lat: 24, lon: 32, altMeters: 24_800_000 };

const DEFAULT_LAYERS: Record<string, boolean> = {
  gibs: false,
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

function formatUtcHhMm(date: Date): string {
  const hh = String(date.getUTCHours()).padStart(2, "0");
  const mm = String(date.getUTCMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

function formatPassCountdownCompact(inMinutes: number): string {
  if (!Number.isFinite(inMinutes) || inMinutes < 0) return "—";
  const rounded = Math.max(1, Math.round(inMinutes));
  const h = Math.floor(rounded / 60);
  const m = rounded % 60;
  return `${String(h).padStart(2, "0")}h ${String(m).padStart(2, "0")}m`;
}

export function TerminalShell() {
  const [bundle, setBundle] = useState<NetonBundle | null>(null);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState<ActiveTab>("globe");

  // Floating UI state — ALL rail popovers CLOSED by default on load
  const [openRailPopover, setOpenRailPopover] = useState<RailPopover>(null);
  const [sitrepOpen, setSitrepOpen] = useState(false);
  const [shockSimOpen, setShockSimOpen] = useState(false);
  const [detailDrawerOpen, setDetailDrawerOpen] = useState(false);
  const [mobileCardOpen, setMobileCardOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);

  // Right Hero Card defaults to Rotterdam WITHOUT zooming globe camera
  const [activeCardRoiId, setActiveCardRoiId] = useState<string | null>(DEFAULT_HERO_ROI_ID);
  const [selectedRoiId, setSelectedRoiId] = useState<string | null>(null);
  const [selectedNoradId, setSelectedNoradId] = useState<number | null>(null);
  const [heroSensorMode, setHeroSensorMode] = useState<HeroSensorMode>("s2");

  // Layers & imagery defaults (cloudless natural Esri Earth by default)
  const [enabledLayers, setEnabledLayers] = useState<Record<string, boolean>>(DEFAULT_LAYERS);
  const [imagerySource, setImagerySource] = useState<ImagerySource>("auto");
  const [changeOverlay, setChangeOverlay] = useState<boolean>(false);
  const [spectralMode, setSpectralMode] = useState<UnifiedSpectralMode>("auto");
  const [layerPriority, setLayerPriority] = useState<LayerPriority>("detail");
  const [hiResEnabled, setHiResEnabled] = useState<boolean>(false);
  const [hideMpcClouds, setHideMpcClouds] = useState<boolean>(false);
  const [showAllChips, setShowAllChips] = useState<boolean>(false);
  const [chipOpacity, setChipOpacity] = useState<number>(0.9);
  const [globalSwipe, setGlobalSwipe] = useState<boolean>(false);
  const [compareSource, setCompareSource] = useState<ImagerySource | null>("esri");
  const [measureMode, setMeasureMode] = useState<boolean>(false);
  const [autoRefreshMin, setAutoRefreshMin] = useState<AutoRefreshMinutes>(30);
  const [refreshNonce, setRefreshNonce] = useState<number>(0);

  // Global Atlas & tactical layers
  const [atlas, setAtlas] = useState<GlobalAtlasPayload | null>(null);
  const [subsea, setSubsea] = useState<SubseaCablesPayload | null>(null);
  const [hazards, setHazards] = useState<HazardsPayload | null>(null);
  const [activeCategories, setActiveCategories] = useState<AtlasCategory[] | "all">("all");
  const [activeChannel, setActiveChannel] = useState<AtlasChannel | "all">("all");
  const [arcMode, setArcMode] = useState<"global" | "focused">("global");
  const [animateFlow, setAnimateFlow] = useState<boolean>(false);
  const [showSubsea, setShowSubsea] = useState<boolean>(false);
  const [showTerminator, setShowTerminator] = useState<boolean>(false);
  const [showHazards, setShowHazards] = useState<boolean>(true);
  const [showCorridorMesh, setShowCorridorMesh] = useState<boolean>(false);
  const [showAllSatellites, setShowAllSatellites] = useState<boolean>(false);
  const [projectionMode, setProjectionMode] = useState<GlobeProjectionMode>("3d");
  const [atlasShock, setAtlasShock] = useState<AtlasShockResult | null>(null);
  const [whatIfResult, setWhatIfResult] = useState<WhatIfResult | null>(null);
  const [trackSatNoradId, setTrackSatNoradId] = useState<number | null>(null);
  const [roiColorMode] = useState<"surprise" | "countdown">("surprise");
  const [watchlistQuery, setWatchlistQuery] = useState("");
  const [watchlistCategory, setWatchlistCategory] = useState<AtlasCategory | "all">("all");

  // Detections & live telemetry readouts
  const [detections, setDetections] = useState<RoiDetectionsPayload | null>(null);
  const [focusTarget, setFocusTarget] = useState<OrbitalGlobeFocusTarget | null>(null);
  const [tileStats, setTileStats] = useState<TileStats>({ ok: 0, err: 0, avgMs: 0 });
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

  // Live UTC clock (empty on SSR to eliminate hydration mismatch #418)
  const [clockUtc, setClockUtc] = useState<string>("");
  useEffect(() => {
    setClockUtc(formatUtcHhMm(new Date()));
    const id = window.setInterval(() => setClockUtc(formatUtcHhMm(new Date())), 30_000);
    return () => window.clearInterval(id);
  }, []);

  // Dual-time state
  const [liveMode, setLiveMode] = useState(true);
  const [tVCutoff, setTVCutoff] = useState<string>("");
  const [tKCutoff, setTKCutoff] = useState<string>("");

  const camUrlRef = useRef<{ lat: number; lon: number; altMeters: number }>({
    lat: GLOBAL_RESET_VIEW.lat,
    lon: GLOBAL_RESET_VIEW.lon,
    altMeters: GLOBAL_RESET_VIEW.altMeters,
  });
  const urlInitAppliedRef = useRef<boolean>(false);
  const urlSyncTimerRef = useRef<number | null>(null);
  const railRef = useRef<HTMLElement | null>(null);
  const railPopoverRef = useRef<HTMLDivElement | null>(null);

  // Close rail popovers on outside click
  useEffect(() => {
    if (!openRailPopover) return;
    const onDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (railRef.current?.contains(target) || railPopoverRef.current?.contains(target)) {
        return;
      }
      setOpenRailPopover(null);
    };
    window.addEventListener("mousedown", onDown);
    return () => window.removeEventListener("mousedown", onDown);
  }, [openRailPopover]);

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

  // Load real detections for active hero card or selected ROI
  const detectionTargetRoiId = activeCardRoiId ?? selectedRoiId;
  useEffect(() => {
    if (!detectionTargetRoiId) {
      setDetections(null);
      return;
    }
    let active = true;
    loadRoiDetections(detectionTargetRoiId).then((det) => {
      if (active) setDetections(det);
    });
    return () => {
      active = false;
    };
  }, [detectionTargetRoiId]);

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
  const { filteredSurpriseByRoi, filteredEvents } = useMemo(() => {
    const out: Record<string, SurpriseEvent> = {};
    if (!events.length) return { filteredSurpriseByRoi: out, filteredEvents: [] as SurpriseEvent[] };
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
    return { filteredSurpriseByRoi: out, filteredEvents: candidates };
  }, [events, liveMode, tKCutoff, tVCutoff]);

  const effectiveSurprise = useMemo(() => {
    if (!bundle?.surprise) return null;
    return {
      ...bundle.surprise,
      latest_by_roi: filteredSurpriseByRoi,
    };
  }, [bundle, filteredSurpriseByRoi]);

  const compiledSats = useMemo(() => compileSatRecs(tles), [tles]);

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

  // Active Hero Card ROI (defaults to Rotterdam on load without zooming globe)
  const heroRoi = useMemo<HeroRoiLike | null>(() => {
    if (!activeCardRoiId) return null;
    const active = rois.find((r) => r.roi_id === activeCardRoiId);
    if (active) return active;
    const atl = atlas?.rois.find((r) => r.roi_id === activeCardRoiId);
    if (atl) return atl;
    return null;
  }, [activeCardRoiId, rois, atlas]);

  const heroDetailRoi = useMemo(
    () => (heroRoi ? rois.find((r) => r.roi_id === heroRoi.roi_id) ?? null : null),
    [heroRoi, rois],
  );
  const heroDetailAtlasRoi = useMemo(
    () => (heroRoi ? atlas?.rois.find((r) => r.roi_id === heroRoi.roi_id) ?? null : null),
    [heroRoi, atlas],
  );

  // Real SGP4 next pass countdown for Hero Card
  const heroNextPass = useMemo(() => {
    if (!heroRoi) {
      return { text: null as string | null, label: heroSensorMode === "s1" ? "S1 Pass" : "S2 Pass" };
    }
    if (!compiledSats.length) {
      return { text: "…" as string | null, label: heroSensorMode === "s1" ? "S1 Pass" : "S2 Pass" };
    }
    const refDate = liveMode || !tVCutoff ? new Date() : new Date(tVCutoff);
    const pred = computeNextPassesForRoi(compiledSats, heroRoi.lat, heroRoi.lon, refDate, 72);
    if (heroSensorMode === "s1") {
      return {
        text: pred.nextS1 ? formatPassCountdownCompact(pred.nextS1.inMinutes) : null,
        label: "S1 Pass",
      };
    }
    return {
      text: pred.nextS2 ? formatPassCountdownCompact(pred.nextS2.inMinutes) : null,
      label: "S2 Pass",
    };
  }, [heroRoi, compiledSats, heroSensorMode, liveMode, tVCutoff]);

  // Real PortWatch vessel match for Hero Card if SAR vessel count absent
  const heroPortWatchTotal = useMemo<number | null>(() => {
    if (!heroRoi) return null;
    const items = bundle?.layers?.layers?.portwatch?.items ?? [];
    let best: { total: number; dist: number } | null = null;
    for (const item of items) {
      if (typeof item.lat !== "number" || typeof item.lon !== "number") continue;
      const d = haversineKm(heroRoi.lat, heroRoi.lon, item.lat, item.lon);
      if (d <= 65) {
        const meta = (item.meta ?? {}) as Record<string, unknown>;
        const nTotal = Number(meta.n_total);
        if (Number.isFinite(nTotal) && (!best || d < best.dist)) {
          best = { total: Math.round(nTotal), dist: d };
        }
      }
    }
    return best?.total ?? null;
  }, [heroRoi, bundle]);

  const heroSurpriseEvents = useMemo(
    () => (heroRoi ? filteredEvents.filter((e) => e.roi_id === heroRoi.roi_id) : []),
    [heroRoi, filteredEvents],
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

  // Real SGP4 next S2/S1 pass predictions for top active ROIs in Sitrep
  const criticalPasses = useMemo(() => {
    if (!compiledSats.length || !atlas) return [];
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
        const pred = computeNextPassesForRoi(compiledSats, r.lat, r.lon, refDate, 72);
        return { roiId: r.roi_id, roiName: r.name, s2: pred.nextS2, s1: pred.nextS1 };
      });
  }, [compiledSats, atlas, liveMode, tVCutoff]);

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
    (roiId: string, openFullDrawer = false) => {
      setActiveCardRoiId(roiId);
      setSelectedRoiId(roiId);
      setSelectedNoradId(null);
      setTrackSatNoradId(null);
      setShockSimOpen(false);
      setDetailDrawerOpen(openFullDrawer);
      setMobileCardOpen(true);
      setOpenRailPopover(null);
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
    setOpenRailPopover(null);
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
      setDetailDrawerOpen(false);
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
    setDetailDrawerOpen(false);
    setShockSimOpen(false);
    setOpenRailPopover(null);
    setActiveTab("globe");
  }, []);

  const handleRunWhatIf = useCallback(
    (nodeId: string, magnitude: number) => {
      if (!bundle?.graph) return;
      setWhatIfResult(simulateClientWhatIf(bundle.graph, nodeId, magnitude));
    },
    [bundle],
  );

  const handleInjectShockFromRoi = useCallback(
    (nodeId: string) => {
      if (!bundle?.graph) return;
      setWhatIfResult(simulateClientWhatIf(bundle.graph, nodeId, -0.5));
      setDetailDrawerOpen(false);
      setActiveTab("graph");
    },
    [bundle],
  );

  const handleResetCamera = useCallback(() => {
    setSelectedRoiId(null);
    setSelectedNoradId(null);
    setTrackSatNoradId(null);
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

  const handleHeroSensorChange = useCallback((mode: HeroSensorMode) => {
    setHeroSensorMode(mode);
    if (mode === "s1") {
      setSpectralMode("sar");
    } else if (mode === "ir") {
      setSpectralMode("swir");
    } else {
      setSpectralMode("rgb");
    }
  }, []);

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
    if (roiParam && (rois.some((r) => r.roi_id === roiParam) || atlas?.rois.some((r) => r.roi_id === roiParam))) {
      setActiveCardRoiId(roiParam);
      setSelectedRoiId(roiParam);
      const r = rois.find((x) => x.roi_id === roiParam) ?? atlas?.rois.find((x) => x.roi_id === roiParam);
      if (r) {
        setFocusTarget({
          lat: Number.isFinite(lat) && sp.has("lat") ? lat : r.lat,
          lon: Number.isFinite(lon) && sp.has("lon") ? lon : r.lon,
          altMeters:
            Number.isFinite(alt) && alt >= 500
              ? alt
              : computeAdaptiveRoiAltMeters(r),
          leftInsetPx: 0,
          rightInsetPx: 0,
          nonce: Date.now(),
        });
      }
    } else if (sp.has("lat") && sp.has("lon") && Number.isFinite(lat) && Number.isFinite(lon)) {
      setFocusTarget({
        lat,
        lon,
        altMeters: Number.isFinite(alt) && alt >= 500 ? alt : GLOBAL_RESET_VIEW.altMeters,
        nonce: Date.now(),
      });
    }
  }, [loading, rois, atlas]);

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
        setDetailDrawerOpen(false);
        setSelectedNoradId(null);
      } else if (k === "escape") {
        setMeasureMode(false);
        setShockSimOpen(false);
        setSitrepOpen(false);
        setOpenRailPopover(null);
        setDetailDrawerOpen(false);
        setMobileCardOpen(false);
      } else if (k === "s") setGlobalSwipe((v) => !v);
      else if (k === "r") handleResetCamera();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [imagerySource, handleResetCamera]);

  const toggleLayer = (key: string) => {
    setEnabledLayers((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const cycleProjection = () => {
    setProjectionMode((prev) =>
      prev === "3d" ? "columbus" : prev === "columbus" ? "2d" : "3d",
    );
  };

  const projectionLabel =
    projectionMode === "3d" ? "3D" : projectionMode === "columbus" ? "2.5D" : "2D";

  const totalRoiCount = atlas?.count_total ?? rois.length;
  const arcCount = atlas?.edge_count ?? 0;
  const liveDisplayClock = liveMode
    ? clockUtc || "--:--"
    : (tVCutoff || tVMax).slice(11, 16) || clockUtc || "--:--";

  const watchlistPool = useMemo(() => {
    const base = atlas?.rois ?? [];
    const q = watchlistQuery.trim().toLowerCase();
    return base
      .filter((r) => {
        if (watchlistCategory !== "all" && r.category !== watchlistCategory) return false;
        if (!q) return true;
        return (
          r.name.toLowerCase().includes(q) ||
          r.country.toLowerCase().includes(q) ||
          r.region.toLowerCase().includes(q) ||
          r.roi_id.toLowerCase().includes(q)
        );
      })
      .sort((a, b) => {
        const aChip = a.monitoring_tier === "ACTIVE_CHIP" ? 1 : 0;
        const bChip = b.monitoring_tier === "ACTIVE_CHIP" ? 1 : 0;
        if (bChip !== aChip) return bChip - aChip;
        if (b.importance !== a.importance) return b.importance - a.importance;
        return a.name.localeCompare(b.name);
      })
      .slice(0, 120);
  }, [atlas, watchlistQuery, watchlistCategory]);

  const toggleRailPopover = (key: Exclude<RailPopover, null>) => {
    setOpenRailPopover((cur) => (cur === key ? null : key));
    if (key) setSitrepOpen(false);
  };

  const showHeroCardDesktop =
    activeTab === "globe" &&
    !loading &&
    Boolean(heroRoi) &&
    !detailDrawerOpen &&
    !selectedSat &&
    !shockSimOpen;

  const showDetailDrawer =
    activeTab === "globe" &&
    !loading &&
    detailDrawerOpen &&
    Boolean(selectedRoi || heroDetailRoi || selectedAtlasRoi || heroDetailAtlasRoi) &&
    !selectedSat &&
    !shockSimOpen;

  const effectiveDetailRoi = selectedRoi ?? heroDetailRoi;
  const effectiveDetailAtlasRoi = selectedAtlasRoi ?? heroDetailAtlasRoi;

  const activeModeSpec = SPECTRAL_MODE_MAP[spectralMode];

  return (
    <div className="relative h-[100dvh] w-screen overflow-hidden bg-[#030508] font-sans text-[#F2F4F7]">
      {/* Static procedural Milky Way & multi-scale starfield canvas (zero RAF loops) */}
      <StarfieldBackdrop />

      {/* Full-bleed 3D Orbital Globe Layer */}
      {!loading && activeTab === "globe" && (
        <div className="fixed inset-0 z-0">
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
            onSelectRoi={(id) => handleSelectRoi(id, false)}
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
            showCorridorMesh={showCorridorMesh}
            showAllSatellites={showAllSatellites}
            onTileStatsChange={setTileStats}
            hideChromeReadouts={true}
          />
        </div>
      )}

      {/* Initial loading state */}
      {loading && (
        <div className="fixed inset-0 z-10 flex items-center justify-center text-[12px] text-[#8E949E]">
          Loading Neton v7 telemetry…
        </div>
      )}

      {/* Secondary Full-Bleed Tabs cleanly framed between floating top bar & bottom timeline */}
      {!loading && activeTab === "graph" && (
        <div className="fixed inset-0 z-10 overflow-hidden px-4 pb-[76px] pt-[80px] lg:px-5">
          <div className="neton-matte-panel h-full w-full overflow-hidden rounded-[14px]">
            {bundle?.graph ? (
              <CausalGraphPanel
                graph={bundle.graph}
                passes={bundle.passes}
                rois={rois}
                whatIfResult={whatIfResult}
                onRunWhatIf={handleRunWhatIf}
                onClearWhatIf={() => setWhatIfResult(null)}
                onSelectRoi={(id) => handleSelectRoi(id, false)}
              />
            ) : (
              <div className="flex h-full w-full items-center justify-center text-[12px] text-[#8E949E]">
                Causal graph unavailable ({formatUtcShort(bundle?.manifest?.generated_at_utc)}).
              </div>
            )}
          </div>
        </div>
      )}

      {!loading && activeTab === "health" && (
        <div className="fixed inset-0 z-10 overflow-hidden px-4 pb-[76px] pt-[80px] lg:px-5">
          <div className="neton-matte-panel neton-scroller h-full w-full overflow-y-auto rounded-[14px]">
            <SensorHealthPanel
              health={bundle?.health ?? null}
              surprise={bundle?.surprise ?? null}
              manifest={bundle?.manifest ?? null}
            />
          </div>
        </div>
      )}

      {!loading && activeTab === "market" && (
        <div className="fixed inset-0 z-10 overflow-hidden px-4 pb-[76px] pt-[80px] lg:px-5">
          <div className="neton-matte-panel neton-scroller h-full w-full overflow-y-auto rounded-[14px]">
            <MarketShadowTab market={bundle?.market ?? null} />
          </div>
        </div>
      )}

      {/* MODULE 1: Top Floating Glass Bar */}
      <header className="neton-glass fixed left-3 right-3 top-4 z-40 flex h-[52px] flex-nowrap items-center justify-between gap-3 rounded-[14px] px-4 lg:left-5 lg:right-5 lg:gap-4">
        {/* Left: Neton Logo + Wordmark */}
        <button
          type="button"
          onClick={() => {
            setActiveTab("globe");
            handleResetCamera();
          }}
          className="flex shrink-0 items-center gap-2.5 whitespace-nowrap"
          aria-label="Neton home — reset globe view"
        >
          <NetonLogo size={26} />
          <span className="text-[18px] font-semibold tracking-[-0.02em] text-[#F2F4F7]">
            Neton
          </span>
        </button>

        {/* Center-Left: 4 Primary Tabs (hidden on narrow mobile to avoid mid-word clipping) */}
        <nav
          aria-label="Primary views"
          role="tablist"
          className="hidden min-w-0 items-center gap-5 md:flex lg:gap-6"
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
                onClick={() => {
                  setActiveTab(tab.id);
                  setOpenRailPopover(null);
                  setSitrepOpen(false);
                }}
                className={`relative shrink-0 whitespace-nowrap py-1 text-[13px] transition-colors ${
                  active
                    ? "font-medium text-[#F2F4F7]"
                    : "font-normal text-[#8E949E] hover:text-[#F2F4F7]"
                }`}
              >
                {tab.label}
                {active && (
                  <span
                    aria-hidden="true"
                    className="absolute bottom-[-5px] left-1/2 h-[3px] w-[3px] -translate-x-1/2 rounded-full bg-[#FFFFFF]"
                  />
                )}
              </button>
            );
          })}
        </nav>

        {/* Center-Right: Search Pill Trigger */}
        <button
          type="button"
          onClick={() => setPaletteOpen(true)}
          aria-label="Open command search (Cmd/Ctrl+K)"
          className="flex h-[32px] shrink-0 items-center gap-2 rounded-full border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.035)] px-3 text-[12px] text-[#8E949E] transition-colors hover:border-[rgba(255,255,255,0.18)] hover:text-[#F2F4F7] sm:w-[210px] lg:w-[240px]"
        >
          <Search className="h-3.5 w-3.5 shrink-0 text-[#8E949E]" strokeWidth={1.6} />
          <span className="hidden flex-1 truncate text-left sm:inline">
            Search ROIs, sensors...
          </span>
          <kbd className="hidden rounded-[4px] border border-[rgba(255,255,255,0.12)] px-1.5 py-0.5 font-sans text-[10px] text-[#8E949E] sm:inline">
            ⌘K
          </kbd>
        </button>

        {/* Right: 2 Compact Status Pills */}
        <div className="flex shrink-0 items-center gap-2">
          <div className="hidden h-[30px] items-center rounded-full border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] px-3 text-[11px] tracking-wide tabular-nums text-[#8E949E] xl:inline-flex">
            {tles.length} SATS • {totalRoiCount} ROIs • {arcCount} ARCS
          </div>

          <button
            type="button"
            onClick={() => {
              setLiveMode((prev) => {
                const next = !prev;
                if (next) {
                  setTVCutoff(tVMax);
                  setTKCutoff(tKMax);
                }
                return next;
              });
            }}
            title={liveMode ? "Live telemetry active (click to toggle replay)" : "Replay mode active (click to return live)"}
            className="inline-flex h-[30px] shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border px-3 text-[11px] font-medium tracking-wide tabular-nums transition-colors"
            style={{
              borderColor: liveMode
                ? "rgba(76,195,138,0.28)"
                : "rgba(217,168,91,0.35)",
              backgroundColor: liveMode
                ? "rgba(76,195,138,0.08)"
                : "rgba(217,168,91,0.10)",
              color: liveMode ? "#4CC38A" : "#D9A85B",
            }}
          >
            <span
              aria-hidden="true"
              className="h-[6px] w-[6px] rounded-full"
              style={{ backgroundColor: liveMode ? "#4CC38A" : "#D9A85B" }}
            />
            <span>
              {liveMode ? `LIVE • ${liveDisplayClock} UTC` : `REPLAY • ${liveDisplayClock}`}
            </span>
          </button>
        </div>
      </header>

      {/* MODULE 2: Left Floating Icon Rail (Globe tab) */}
      {!loading && activeTab === "globe" && (
        <>
          <aside
            ref={railRef}
            aria-label="Workspace tools"
            className="neton-glass fixed left-3 top-1/2 z-30 flex w-[44px] -translate-y-1/2 flex-col items-center gap-2 rounded-[14px] py-[10px] lg:left-5 lg:w-[52px]"
          >
            {/* Group 1: Views & Drawers */}
            <button
              type="button"
              title="Orbital Globe"
              aria-label="Orbital Globe"
              onClick={() => {
                setActiveTab("globe");
                setOpenRailPopover(null);
                setSitrepOpen(false);
              }}
              className={`flex h-[34px] w-[34px] items-center justify-center rounded-[9px] transition-colors ${
                openRailPopover === null && !sitrepOpen
                  ? "bg-[#FFFFFF] text-[#0B0D0F]"
                  : "text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
              }`}
            >
              <Globe className="h-[18px] w-[18px]" strokeWidth={1.6} />
            </button>

            <button
              type="button"
              title="Watchlist, Corridors & Shock Sim"
              aria-label="Open Watchlist and Corridors"
              aria-expanded={openRailPopover === "watchlist"}
              onClick={() => toggleRailPopover("watchlist")}
              className={`flex h-[34px] w-[34px] items-center justify-center rounded-[9px] transition-colors ${
                openRailPopover === "watchlist"
                  ? "bg-[#FFFFFF] text-[#0B0D0F]"
                  : "text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
              }`}
            >
              <Network className="h-[18px] w-[18px]" strokeWidth={1.5} />
            </button>

            <button
              type="button"
              title="Sitrep & Proximity Hazards"
              aria-label="Open Sitrep"
              aria-expanded={sitrepOpen}
              onClick={() => {
                setSitrepOpen((v) => !v);
                setOpenRailPopover(null);
              }}
              className={`relative flex h-[34px] w-[34px] items-center justify-center rounded-[9px] transition-colors ${
                sitrepOpen
                  ? "bg-[#FFFFFF] text-[#0B0D0F]"
                  : "text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
              }`}
            >
              <Activity className="h-[18px] w-[18px]" strokeWidth={1.5} />
              {hazardAlerts.length > 0 && !sitrepOpen && (
                <span
                  aria-hidden="true"
                  className="absolute right-[6px] top-[6px] h-[5px] w-[5px] rounded-full bg-[#D66862]"
                />
              )}
            </button>

            <button
              type="button"
              title="Market Shadow & AI Detections"
              aria-label="Open Market Shadow summary"
              aria-expanded={openRailPopover === "market"}
              onClick={() => toggleRailPopover("market")}
              className={`flex h-[34px] w-[34px] items-center justify-center rounded-[9px] transition-colors ${
                openRailPopover === "market"
                  ? "bg-[#FFFFFF] text-[#0B0D0F]"
                  : "text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
              }`}
            >
              <BarChart2 className="h-[18px] w-[18px]" strokeWidth={1.5} />
            </button>

            <div
              aria-hidden="true"
              className="mx-auto my-0.5 h-px w-6 bg-[rgba(255,255,255,0.13)]"
            />

            {/* Group 2: Map Tools */}
            <button
              type="button"
              title="Measure geodesic distance (D)"
              aria-label="Toggle measure tool"
              aria-pressed={measureMode}
              onClick={() => setMeasureMode((v) => !v)}
              className={`flex h-[34px] w-[34px] items-center justify-center rounded-[9px] transition-colors ${
                measureMode
                  ? "bg-[#FFFFFF] text-[#0B0D0F]"
                  : "text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
              }`}
            >
              <Ruler className="h-[18px] w-[18px]" strokeWidth={1.5} />
            </button>

            <button
              type="button"
              title="Swipe comparison (S)"
              aria-label="Toggle swipe compare"
              aria-pressed={globalSwipe}
              onClick={() =>
                setGlobalSwipe((v) => {
                  const next = !v;
                  if (next && (!compareSource || compareSource === imagerySource)) {
                    setCompareSource(imagerySource === "esri" ? "gibs" : "esri");
                  }
                  return next;
                })
              }
              className={`flex h-[34px] w-[34px] items-center justify-center rounded-[9px] transition-colors ${
                globalSwipe
                  ? "bg-[#FFFFFF] text-[#0B0D0F]"
                  : "text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
              }`}
            >
              <Columns2 className="h-[18px] w-[18px]" strokeWidth={1.5} />
            </button>

            <button
              type="button"
              title="Imagery, Bands & Layers"
              aria-label="Open Layers popover"
              aria-expanded={openRailPopover === "layers"}
              onClick={() => toggleRailPopover("layers")}
              className={`flex h-[34px] w-[34px] items-center justify-center rounded-[9px] transition-colors ${
                openRailPopover === "layers"
                  ? "bg-[#FFFFFF] text-[#0B0D0F]"
                  : "text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
              }`}
            >
              <Layers className="h-[18px] w-[18px]" strokeWidth={1.5} />
            </button>

            <button
              type="button"
              title={`Projection: ${projectionLabel} (click to cycle 3D / 2.5D / 2D)`}
              aria-label={`Projection ${projectionLabel}`}
              onClick={cycleProjection}
              className="flex h-[34px] w-[34px] items-center justify-center rounded-[9px] text-[11px] font-medium text-[#8E949E] transition-colors hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
            >
              {projectionLabel}
            </button>

            <button
              type="button"
              title="Settings, Tile Stats & Attribution"
              aria-label="Open Settings popover"
              aria-expanded={openRailPopover === "settings"}
              onClick={() => toggleRailPopover("settings")}
              className={`flex h-[34px] w-[34px] items-center justify-center rounded-[9px] transition-colors ${
                openRailPopover === "settings"
                  ? "bg-[#FFFFFF] text-[#0B0D0F]"
                  : "text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
              }`}
            >
              <Settings className="h-[18px] w-[18px]" strokeWidth={1.5} />
            </button>
          </aside>

          {/* Rail Popovers (CLOSED by default; only open popover has backdrop-filter) */}
          {openRailPopover === "watchlist" && (
            <div
              ref={railPopoverRef}
              role="dialog"
              aria-label="Watchlist and Corridors"
              className="neton-glass-popover fixed left-[64px] top-1/2 z-30 flex max-h-[min(580px,calc(100vh-160px))] w-[312px] max-w-[calc(100vw-80px)] -translate-y-1/2 flex-col overflow-hidden rounded-[16px] text-[#F2F4F7] lg:left-[84px]"
            >
              <div className="flex items-center justify-between border-b border-[rgba(255,255,255,0.08)] px-4 py-3">
                <div>
                  <div className="text-[12.5px] font-semibold text-[#F2F4F7]">
                    Global Watchlist
                  </div>
                  <div className="text-[10.5px] tabular-nums text-[#8E949E]">
                    {totalRoiCount} ROIs • {arcCount} arcs
                  </div>
                </div>
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => {
                      setOpenRailPopover(null);
                      setShockSimOpen(true);
                      setDetailDrawerOpen(false);
                    }}
                    className="flex h-[26px] items-center gap-1 rounded-[6px] bg-[#FFFFFF] px-2 text-[10.5px] font-semibold text-[#0B0D0F] hover:bg-[#E8EAED]"
                  >
                    <Zap className="h-3 w-3 text-[#D66862]" strokeWidth={1.8} />
                    <span>Shock</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => setOpenRailPopover(null)}
                    aria-label="Close watchlist"
                    className="flex h-6 w-6 items-center justify-center rounded-full text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
                  >
                    <X className="h-3.5 w-3.5" strokeWidth={1.6} />
                  </button>
                </div>
              </div>

              {/* Corridors quick jumps */}
              <div className="flex flex-wrap gap-1 border-b border-[rgba(255,255,255,0.08)] px-4 py-2.5">
                {CORRIDOR_BOOKMARKS.map((c) => (
                  <button
                    key={c.id}
                    type="button"
                    onClick={() => handleSelectCorridor(c)}
                    className="rounded-full border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] px-2.5 py-0.5 text-[10.5px] text-[#8E949E] transition-colors hover:border-[rgba(255,255,255,0.20)] hover:text-[#F2F4F7]"
                  >
                    {c.label}
                  </button>
                ))}
              </div>

              {/* Search + Category filter */}
              <div className="space-y-2 border-b border-[rgba(255,255,255,0.08)] px-4 py-2.5">
                <input
                  type="text"
                  value={watchlistQuery}
                  onChange={(e) => setWatchlistQuery(e.target.value)}
                  placeholder={`Search ${totalRoiCount} ROIs…`}
                  className="w-full rounded-[8px] border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] px-2.5 py-1.5 text-[11.5px] text-[#F2F4F7] placeholder:text-[#5F6670] focus:border-[rgba(255,255,255,0.24)] focus:outline-none"
                />
                <div className="flex flex-wrap gap-1">
                  <button
                    type="button"
                    onClick={() => setWatchlistCategory("all")}
                    className={`rounded-[5px] border px-1.5 py-0.5 text-[10px] ${
                      watchlistCategory === "all"
                        ? "border-[rgba(217,168,91,0.55)] bg-[rgba(217,168,91,0.16)] text-[#E6BE7A]"
                        : "border-[rgba(255,255,255,0.08)] text-[#8E949E] hover:text-[#F2F4F7]"
                    }`}
                  >
                    All
                  </button>
                  {ATLAS_CATEGORY_ORDER.map((cat) => (
                    <button
                      key={cat}
                      type="button"
                      onClick={() => setWatchlistCategory(cat)}
                      className={`rounded-[5px] border px-1.5 py-0.5 text-[10px] ${
                        watchlistCategory === cat
                          ? "border-[rgba(217,168,91,0.55)] bg-[rgba(217,168,91,0.16)] text-[#E6BE7A]"
                          : "border-[rgba(255,255,255,0.08)] text-[#8E949E] hover:text-[#F2F4F7]"
                      }`}
                    >
                      {ATLAS_CATEGORY_META[cat].short}
                    </button>
                  ))}
                </div>
              </div>

              {/* List */}
              <div className="neton-scroller flex-1 divide-y divide-[rgba(255,255,255,0.06)] overflow-y-auto">
                {watchlistPool.map((r) => {
                  const isActive = r.roi_id === (selectedRoiId ?? activeCardRoiId);
                  return (
                    <button
                      key={r.roi_id}
                      type="button"
                      onClick={() => handleSelectRoi(r.roi_id, false)}
                      className={`flex w-full items-center justify-between gap-2 px-4 py-2 text-left transition-colors ${
                        isActive
                          ? "bg-[rgba(255,255,255,0.08)]"
                          : "hover:bg-[rgba(255,255,255,0.04)]"
                      }`}
                    >
                      <div className="min-w-0">
                        <div className="neton-truncate text-[12px] font-medium text-[#F2F4F7]">
                          {r.name}
                        </div>
                        <div className="neton-truncate text-[10.5px] text-[#8E949E]">
                          {r.country} • {ATLAS_CATEGORY_META[r.category].short}
                        </div>
                      </div>
                      <span className="shrink-0 text-[10px] tabular-nums text-[#8E949E]">
                        {r.monitoring_tier === "ACTIVE_CHIP" ? "CHIP" : `${r.importance}★`}
                      </span>
                    </button>
                  );
                })}
                {watchlistPool.length === 0 && (
                  <div className="px-4 py-6 text-center text-[11.5px] text-[#5F6670]">
                    No matching ROIs.
                  </div>
                )}
              </div>
            </div>
          )}

          {openRailPopover === "market" && (
            <div
              ref={railPopoverRef}
              role="dialog"
              aria-label="Market Shadow and AI Detections summary"
              className="neton-glass-popover fixed left-[64px] top-1/2 z-30 w-[296px] max-w-[calc(100vw-80px)] -translate-y-1/2 rounded-[16px] p-4 text-[#F2F4F7] lg:left-[84px]"
            >
              <div className="mb-3 flex items-center justify-between">
                <span className="text-[12.5px] font-semibold">Market &amp; AI Summary</span>
                <button
                  type="button"
                  onClick={() => setOpenRailPopover(null)}
                  aria-label="Close summary"
                  className="flex h-6 w-6 items-center justify-center rounded-full text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
                >
                  <X className="h-3.5 w-3.5" strokeWidth={1.6} />
                </button>
              </div>
              <div className="grid grid-cols-2 gap-2">
                <div className="neton-kpi-tile px-3 py-2">
                  <div className="text-[16px] font-semibold tabular-nums text-[#4CC38A]">
                    {bundle?.visionSummary?.detections_count ?? 0}
                  </div>
                  <div className="text-[10.5px] text-[#8E949E]">AI Detections</div>
                </div>
                <div className="neton-kpi-tile px-3 py-2">
                  <div className="text-[16px] font-semibold tabular-nums text-[#D9A85B]">
                    {bundle?.chips?.total_chips ?? 0}
                  </div>
                  <div className="text-[10.5px] text-[#8E949E]">R2 Chips</div>
                </div>
                <div className="neton-kpi-tile px-3 py-2">
                  <div className="text-[16px] font-semibold tabular-nums text-[#F2F4F7]">
                    {bundle?.surprise?.events.length ?? 0}
                  </div>
                  <div className="text-[10.5px] text-[#8E949E]">Surprise Events</div>
                </div>
                <div className="neton-kpi-tile px-3 py-2">
                  <div className="text-[16px] font-semibold tabular-nums text-[#D66862]">
                    {hazardAlerts.length}
                  </div>
                  <div className="text-[10.5px] text-[#8E949E]">Hazard Matches</div>
                </div>
              </div>
              <button
                type="button"
                onClick={() => {
                  setOpenRailPopover(null);
                  setActiveTab("market");
                }}
                className="mt-3 h-[34px] w-full rounded-[8px] bg-[#FFFFFF] text-[12px] font-semibold text-[#0B0D0F] transition-colors hover:bg-[#E8EAED]"
              >
                Open Market Shadow
              </button>
            </div>
          )}

          {openRailPopover === "layers" && (
            <div
              ref={railPopoverRef}
              role="dialog"
              aria-label="Imagery and Layer controls"
              className="neton-glass-popover fixed left-[64px] top-1/2 z-30 flex max-h-[min(600px,calc(100vh-160px))] w-[308px] max-w-[calc(100vw-80px)] -translate-y-1/2 flex-col overflow-hidden rounded-[16px] text-[#F2F4F7] lg:left-[84px]"
            >
              <div className="flex items-center justify-between border-b border-[rgba(255,255,255,0.08)] px-4 py-3">
                <span className="text-[12.5px] font-semibold">Imagery &amp; Layers</span>
                <button
                  type="button"
                  onClick={() => setOpenRailPopover(null)}
                  aria-label="Close layers"
                  className="flex h-6 w-6 items-center justify-center rounded-full text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
                >
                  <X className="h-3.5 w-3.5" strokeWidth={1.6} />
                </button>
              </div>

              <div className="neton-scroller flex-1 space-y-4 overflow-y-auto px-4 py-3.5 text-[11.5px]">
                {/* Feed */}
                <div>
                  <div className="mb-1.5 flex items-center justify-between">
                    <span className="text-[10.5px] font-medium uppercase tracking-wider text-[#8E949E]">
                      Feed
                    </span>
                    <span className="text-[10.5px] text-[#5F6670]">
                      {sourceResolutionLabel(imagerySource)}
                    </span>
                  </div>
                  <div className="flex flex-wrap gap-1">
                    {IMAGERY_SOURCES.map((src) => {
                      const active = imagerySource === src.id;
                      return (
                        <button
                          key={src.id}
                          type="button"
                          aria-pressed={active}
                          onClick={() => {
                            setImagerySource(src.id);
                            if (!isModeSupportedBySource(src.id, spectralMode)) {
                              setSpectralMode(getDefaultModeForSource(src.id));
                            }
                            if (compareSource === src.id) {
                              setCompareSource(src.id === "esri" ? "gibs" : "esri");
                            }
                          }}
                          className={`rounded-[6px] border px-2 py-1 text-[10.5px] font-medium transition-colors ${
                            active
                              ? "border-[rgba(217,168,91,0.55)] bg-[rgba(217,168,91,0.16)] text-[#E6BE7A]"
                              : "border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] text-[#8E949E] hover:text-[#F2F4F7]"
                          }`}
                        >
                          {sourceDisplayLabel(src.id)}
                        </button>
                      );
                    })}
                  </div>
                  {imagerySource === "esri" && (
                    <label className="mt-2 flex cursor-pointer items-center justify-between py-0.5">
                      <span className="text-[#8E949E]">Change overlay</span>
                      <input
                        type="checkbox"
                        checked={changeOverlay}
                        onChange={() => setChangeOverlay((v) => !v)}
                        className="neton-switch"
                      />
                    </label>
                  )}
                </div>

                {/* Band */}
                <div>
                  <div className="mb-1.5 flex items-center justify-between">
                    <span className="text-[10.5px] font-medium uppercase tracking-wider text-[#8E949E]">
                      Spectral Band
                    </span>
                    <span className="text-[10.5px] text-[#5F6670]">
                      {activeModeSpec.scopeLabel}
                    </span>
                  </div>
                  <div className="grid grid-cols-4 gap-1">
                    {SPECTRAL_MODES.filter((m) => m.id !== "base").map((m) => {
                      const supported = isModeSupportedBySource(imagerySource, m.id);
                      const active = spectralMode === m.id && supported;
                      return (
                        <button
                          key={m.id}
                          type="button"
                          aria-pressed={active}
                          disabled={!supported}
                          onClick={() => {
                            setSpectralMode(m.id);
                            if (!m.gibs) setGlobalSwipe(false);
                          }}
                          className={`rounded-[6px] border px-1.5 py-1 text-center text-[10.5px] transition-colors ${
                            !supported
                              ? "cursor-not-allowed border-[rgba(255,255,255,0.04)] text-[#5F6670]/45"
                              : active
                                ? "border-[rgba(217,168,91,0.55)] bg-[rgba(217,168,91,0.16)] text-[#E6BE7A]"
                                : "border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] text-[#8E949E] hover:text-[#F2F4F7]"
                          }`}
                        >
                          {modeDisplayLabel(m.id)}
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* Toggles */}
                <div className="space-y-1.5 border-t border-[rgba(255,255,255,0.08)] pt-3">
                  <div className="mb-1 text-[10.5px] font-medium uppercase tracking-wider text-[#8E949E]">
                    Layers
                  </div>
                  {[
                    {
                      label: "GIBS Clouds (NRT)",
                      checked: enabledLayers.gibs !== false,
                      onChange: () => toggleLayer("gibs"),
                    },
                    {
                      label: "Subsea Cables",
                      checked: showSubsea,
                      onChange: () => setShowSubsea((v) => !v),
                    },
                    {
                      label: "Day/Night Terminator",
                      checked: showTerminator,
                      onChange: () => setShowTerminator((v) => !v),
                    },
                    {
                      label: "Orbits & Footprints",
                      checked: enabledLayers.orbits !== false,
                      onChange: () => toggleLayer("orbits"),
                    },
                    {
                      label: "All 20 Satellites",
                      checked: showAllSatellites,
                      onChange: () => setShowAllSatellites((v) => !v),
                    },
                    {
                      label: "AI Detections & Masks",
                      checked: enabledLayers.vision !== false,
                      onChange: () => toggleLayer("vision"),
                    },
                    {
                      label: "Hazards",
                      checked: showHazards,
                      onChange: () => setShowHazards((v) => !v),
                    },
                    {
                      label: "Corridor Mesh",
                      checked: showCorridorMesh,
                      onChange: () => setShowCorridorMesh((v) => !v),
                    },
                    {
                      label: "Change overlay",
                      checked: changeOverlay,
                      onChange: () => setChangeOverlay((v) => !v),
                    },
                    {
                      label: "10m zoom (MPC)",
                      checked: hiResEnabled,
                      onChange: () => setHiResEnabled((v) => !v),
                    },
                    {
                      label: "Hide clouds",
                      checked: hideMpcClouds,
                      onChange: () => setHideMpcClouds((v) => !v),
                    },
                    {
                      label: "All chips (R2)",
                      checked: showAllChips,
                      onChange: () => setShowAllChips((v) => !v),
                    },
                  ].map((item) => (
                    <label
                      key={item.label}
                      className="flex cursor-pointer items-center justify-between gap-2 rounded-[6px] px-1 py-1 hover:bg-[rgba(255,255,255,0.04)]"
                    >
                      <span className="text-[#F2F4F7]">{item.label}</span>
                      <input
                        type="checkbox"
                        checked={item.checked}
                        onChange={item.onChange}
                        className="neton-switch"
                      />
                    </label>
                  ))}
                </div>

                {/* Arc Mode & Opacity */}
                <div className="space-y-3 border-t border-[rgba(255,255,255,0.08)] pt-3">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[#8E949E]">Opacity</span>
                    <input
                      type="range"
                      min={0}
                      max={100}
                      value={Math.round(chipOpacity * 100)}
                      onChange={(e) => setChipOpacity(Number(e.target.value) / 100)}
                      aria-label="Imagery overlay opacity"
                      className="neton-slider w-32"
                    />
                    <span className="w-8 text-right text-[10.5px] tabular-nums text-[#8E949E]">
                      {Math.round(chipOpacity * 100)}%
                    </span>
                  </div>

                  <div className="flex items-center justify-between">
                    <span className="text-[#8E949E]">Priority</span>
                    <div className="flex gap-1">
                      {(["detail", "newest"] as const).map((p) => (
                        <button
                          key={p}
                          type="button"
                          onClick={() => setLayerPriority(p)}
                          className={`rounded-[5px] border px-2 py-0.5 text-[10.5px] capitalize ${
                            layerPriority === p
                              ? "border-[rgba(217,168,91,0.55)] bg-[rgba(217,168,91,0.16)] text-[#E6BE7A]"
                              : "border-[rgba(255,255,255,0.08)] text-[#8E949E]"
                          }`}
                        >
                          {p}
                        </button>
                      ))}
                    </div>
                  </div>

                  <div className="flex items-center justify-between">
                    <span className="text-[#8E949E]">Sync</span>
                    <button
                      type="button"
                      onClick={() =>
                        setAutoRefreshMin((m) => (m === 30 ? 15 : m === 15 ? 0 : 30))
                      }
                      className="rounded-[5px] border border-[rgba(255,255,255,0.10)] bg-[rgba(255,255,255,0.03)] px-2.5 py-0.5 text-[10.5px] text-[#F2F4F7]"
                    >
                      {autoRefreshMin === 0 ? "Off" : `${autoRefreshMin}m`}
                    </button>
                  </div>

                  <div className="flex items-center justify-between">
                    <span className="text-[#8E949E]">Arc mode</span>
                    <div className="flex gap-1">
                      {(["global", "focused"] as const).map((mode) => (
                        <button
                          key={mode}
                          type="button"
                          onClick={() => setArcMode(mode)}
                          className={`rounded-[5px] border px-2 py-0.5 text-[10.5px] capitalize ${
                            arcMode === mode
                              ? "border-[rgba(217,168,91,0.55)] bg-[rgba(217,168,91,0.16)] text-[#E6BE7A]"
                              : "border-[rgba(255,255,255,0.08)] text-[#8E949E]"
                          }`}
                        >
                          {mode}
                        </button>
                      ))}
                    </div>
                  </div>
                </div>
              </div>
            </div>
          )}

          {openRailPopover === "settings" && (
            <div
              ref={railPopoverRef}
              role="dialog"
              aria-label="Settings and Attribution"
              className="neton-glass-popover fixed left-[64px] top-1/2 z-30 w-[300px] max-w-[calc(100vw-80px)] -translate-y-1/2 space-y-3 rounded-[16px] p-4 text-[11.5px] text-[#F2F4F7] lg:left-[84px]"
            >
              <div className="flex items-center justify-between">
                <span className="text-[12.5px] font-semibold">Terminal Settings</span>
                <button
                  type="button"
                  onClick={() => setOpenRailPopover(null)}
                  aria-label="Close settings"
                  className="flex h-6 w-6 items-center justify-center rounded-full text-[#8E949E] hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
                >
                  <X className="h-3.5 w-3.5" strokeWidth={1.6} />
                </button>
              </div>

              <div className="neton-kpi-tile flex items-center justify-between px-3 py-2 text-[11px] tabular-nums">
                <span className="text-[#8E949E]">Tiles</span>
                <span className="text-[#F2F4F7]">
                  <span className="text-[#4CC38A]">{tileStats.ok} ok</span> /{" "}
                  <span className={tileStats.err > 0 ? "text-[#D66862]" : "text-[#8E949E]"}>
                    {tileStats.err} err
                  </span>{" "}
                  / {tileStats.avgMs} ms
                </span>
              </div>

              <div className="space-y-1.5 text-[11px] text-[#8E949E]">
                <div className="flex items-center justify-between">
                  <span>R2 Mosaic</span>
                  <span className="tabular-nums text-[#F2F4F7]">
                    {mosaicStats.rendered}/{mosaicStats.total} chips
                  </span>
                </div>
                <div className="flex items-center justify-between">
                  <span>GIBS NRT</span>
                  <span className="tabular-nums text-[#F2F4F7]">
                    {gibsStatus.effectiveDate ?? "Off"}
                  </span>
                </div>
                <div className="flex items-center justify-between">
                  <span>Bundle age</span>
                  <span className="tabular-nums text-[#F2F4F7]">
                    {bundle?.manifest
                      ? `${formatRelativeAge(bundle.manifest.generated_at_utc)} ago`
                      : "—"}
                  </span>
                </div>
                <div className="flex items-center justify-between pt-1">
                  <span>Live Sync</span>
                  <button
                    type="button"
                    onClick={() =>
                      setAutoRefreshMin((m) => (m === 30 ? 15 : m === 15 ? 0 : 30))
                    }
                    className="rounded-[5px] border border-[rgba(255,255,255,0.12)] px-2 py-0.5 text-[#F2F4F7]"
                  >
                    {autoRefreshMin === 0 ? "Off" : `${autoRefreshMin}m`}
                  </button>
                </div>
              </div>

              <button
                type="button"
                onClick={() => {
                  handleResetCamera();
                  setOpenRailPopover(null);
                }}
                className="flex h-[32px] w-full items-center justify-center gap-1.5 rounded-[8px] border border-[rgba(255,255,255,0.12)] bg-[rgba(255,255,255,0.03)] text-[11.5px] font-medium text-[#F2F4F7] hover:bg-[rgba(255,255,255,0.07)]"
              >
                <RotateCcw className="h-3.5 w-3.5" strokeWidth={1.6} />
                <span>Reset Globe View</span>
              </button>

              <p className="border-t border-[rgba(255,255,255,0.08)] pt-2.5 text-[10px] leading-relaxed text-[#5F6670]">
                Esri, Maxar, Earthstar Geographics, NASA GIBS, TeleGeography, CelesTrak, USGS, NASA EONET
              </p>
            </div>
          )}

          {/* Sitrep Drawer (from left rail Activity icon) */}
          <SitrepDrawer
            open={sitrepOpen}
            hazardAlerts={hazardAlerts}
            hazards={hazards}
            layers={bundle?.layers ?? null}
            tles={bundle?.tles ?? null}
            criticalPasses={criticalPasses}
            onJumpToRoi={(id) => handleSelectRoi(id, false)}
            onJumpToLatLon={(lat, lon, altMeters = 1_800_000) => {
              setFocusTarget({ lat, lon, altMeters, nonce: Date.now() });
            }}
            onClose={() => setSitrepOpen(false)}
          />
        </>
      )}

      {/* MODULE 3: Right Floating Inspector Card (Desktop >= 1024px) */}
      {showHeroCardDesktop && heroRoi && (
        <div className="fixed right-5 top-1/2 z-20 hidden -translate-y-1/2 lg:block">
          <RoiHeroCard
            roi={heroRoi}
            chipPairs={bundle?.chips?.pairs_by_roi?.[heroRoi.roi_id] ?? []}
            detections={detections?.roi_id === heroRoi.roi_id ? detections : null}
            surpriseEvents={heroSurpriseEvents}
            nextPassText={heroNextPass.text}
            nextPassLabel={heroNextPass.label}
            sensorMode={heroSensorMode}
            onSensorModeChange={handleHeroSensorChange}
            portWatchTotal={heroPortWatchTotal}
            onInspect={() => setDetailDrawerOpen(true)}
            onClose={() => {
              setActiveCardRoiId(null);
              setSelectedRoiId(null);
            }}
          />
        </div>
      )}

      {/* Mobile Toggleable Bottom Sheet for RoiHeroCard (< 1024px) */}
      {!loading && activeTab === "globe" && heroRoi && !showDetailDrawer && !selectedSat && !shockSimOpen && (
        <div className="lg:hidden">
          {!mobileCardOpen ? (
            <button
              type="button"
              onClick={() => setMobileCardOpen(true)}
              className="neton-glass fixed bottom-[76px] right-3 z-20 flex h-[34px] items-center gap-2 rounded-full px-3.5 text-[11.5px] font-medium text-[#F2F4F7]"
            >
              <span className="h-1.5 w-1.5 rounded-full bg-[#4CC38A]" />
              <span className="max-w-[140px] truncate">
                {heroRoi.name.replace(/\s*\([^)]*\)\s*/g, "").trim()}
              </span>
            </button>
          ) : (
            <div className="fixed bottom-[72px] left-1/2 z-30 w-[min(calc(100vw-24px),340px)] -translate-x-1/2">
              <RoiHeroCard
                roi={heroRoi}
                chipPairs={bundle?.chips?.pairs_by_roi?.[heroRoi.roi_id] ?? []}
                detections={detections?.roi_id === heroRoi.roi_id ? detections : null}
                surpriseEvents={heroSurpriseEvents}
                nextPassText={heroNextPass.text}
                nextPassLabel={heroNextPass.label}
                sensorMode={heroSensorMode}
                onSensorModeChange={handleHeroSensorChange}
                portWatchTotal={heroPortWatchTotal}
                onInspect={() => {
                  setMobileCardOpen(false);
                  setDetailDrawerOpen(true);
                }}
                onClose={() => setMobileCardOpen(false)}
                className="w-full max-h-[60vh]"
              />
            </div>
          )}
        </div>
      )}

      {/* Detailed Floating Inspector Drawer (opened via "Inspect ROI") */}
      {showDetailDrawer && (
        <div className="fixed bottom-[76px] right-3 top-[80px] z-30 w-[min(420px,calc(100vw-24px))] lg:right-5">
          {effectiveDetailRoi && (
            <RoiDrawer
              roi={effectiveDetailRoi}
              chipPairs={bundle?.chips?.pairs_by_roi?.[effectiveDetailRoi.roi_id] ?? []}
              detections={
                detections?.roi_id === effectiveDetailRoi.roi_id ? detections : null
              }
              surpriseEvent={filteredSurpriseByRoi[effectiveDetailRoi.roi_id] ?? null}
              nextPass={bundle?.passes?.next_pass_by_roi?.[effectiveDetailRoi.roi_id] ?? null}
              onSelectSatellite={handleSelectSatellite}
              onInjectShock={handleInjectShockFromRoi}
              onClose={() => setDetailDrawerOpen(false)}
            />
          )}

          {!effectiveDetailRoi && effectiveDetailAtlasRoi && atlas && (
            <AtlasRoiDrawer
              roi={effectiveDetailAtlasRoi}
              atlas={atlas}
              tles={tles}
              hazardAlerts={hazardAlerts}
              simTimeMs={liveMode || !tVCutoff ? Date.now() : Date.parse(tVCutoff)}
              onSelectRoi={(id) => handleSelectRoi(id, true)}
              onSimulateShock={(roiId) => {
                setDetailDrawerOpen(false);
                handleRunAtlasShock(roiId, -0.6, "supply_volume");
              }}
              onClose={() => setDetailDrawerOpen(false)}
            />
          )}
        </div>
      )}

      {/* Satellite Panel (opened when clicking a satellite) */}
      {!loading && activeTab === "globe" && selectedSat && !shockSimOpen && (
        <div className="fixed bottom-[76px] right-3 top-[80px] z-30 w-[min(360px,calc(100vw-24px))] lg:right-5">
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
            onSelectRoi={(id) => handleSelectRoi(id, false)}
            onClose={() => {
              setTrackSatNoradId(null);
              setSelectedNoradId(null);
            }}
          />
        </div>
      )}

      {/* What-If Shock Simulator */}
      <ShockSimPanel
        open={shockSimOpen && activeTab === "globe"}
        atlas={atlas}
        shockResult={atlasShock}
        defaultRoiId={selectedRoiId ?? activeCardRoiId}
        onRunShock={handleRunAtlasShock}
        onResetShock={() => setAtlasShock(null)}
        onJumpToRoi={(id) => handleSelectRoi(id, false)}
        onClose={() => setShockSimOpen(false)}
      />

      {/* MODULE 4: Bottom Centered Floating Timeline */}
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

      {/* Command Palette (⌘K) */}
      <CommandPalette
        open={paletteOpen}
        rois={rois}
        atlasRois={atlas?.rois ?? []}
        satellites={tles}
        hazards={hazards?.events ?? []}
        subseaCables={subsea?.features ?? []}
        onSelectRoi={(id) => handleSelectRoi(id, false)}
        onSelectSatellite={handleSelectSatellite}
        onSelectHazard={handleSelectHazard}
        onSelectCorridor={handleSelectCorridor}
        onSelectCable={handleSelectCable}
        onClose={() => setPaletteOpen(false)}
      />
    </div>
  );
}
