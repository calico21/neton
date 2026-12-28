import { create } from "zustand";
import { FlyToInterpolator } from "@deck.gl/core";
import type { FeatureCollection } from "geojson";
import { BALTIC_VIEW, GIBRALTAR_VIEW, GLOBAL_VIEW } from "../lib/presets";
import type {
  AdsbAircraft,
  AoiInfo,
  AreaDossierResponse,
  ArtifactResponse,
  BasemapMode,
  ConclusionItem,
  ConnectorHealthItem,
  DomainGroupItem,
  EntityDetailResponse,
  ExtraLayersResponse,
  FusionAlert,
  GraphResponse,
  HealthResponse,
  HotspotItem,
  ImageryScene,
  IntelFeedResponse,
  MacroResponse,
  OrbitSat,
  SarDetection,
  SarScene,
  Selection,
  SnapshotResponse,
  SourceInfo,
  VerdictItem,
  ViewState,
  WeatherPoint,
  WorkspaceMode,
} from "../types/api";

export interface LayerToggles {
  opensky: boolean;
  adsbMil: boolean;
  gpsjam: boolean;
  ais: boolean;
  trails: boolean;
  orbits: boolean;
  quakes: boolean;
  gdelt: boolean;
  globalHazards: boolean;
  sar: boolean;
  cyber: boolean;
  firms: boolean;
  weather: boolean;
  uncertaintyRings: boolean;
  infraCore: boolean;
  powerPoints: boolean;
  globalInfra: boolean;
  cables: boolean;
  pipelines: boolean;
  zones: boolean;
  airspace: boolean;
  powerLines: boolean;
  transport: boolean;
  infraArcs: boolean;
  eventArcs: boolean;
  alertBeacons: boolean;
  h3Hex: boolean;
  aoiBox: boolean;
}

export type AlertFilterMode = "critical" | "elevated" | "all";

export interface HoverTooltip {
  x: number;
  y: number;
  text: string;
}

interface TerminalState {
  // Navigation & layout
  workspace: WorkspaceMode;
  layerDockOpen: boolean;
  inspectorOpen: boolean;
  inspectorTab: "detail" | "dossier";
  commandPaletteOpen: boolean;

  // Bitemporal controls
  tV: string;
  tK: string;
  lockTk: boolean;
  playing: boolean;
  trackWindowMin: number;
  eventWindowMode: "all" | "1" | "7" | "30";

  // Spatial scope & viewport
  selectedAoi: string;
  activePresetId: string | null;
  globalScope: boolean;
  viewState: ViewState;
  basemap: BasemapMode;
  showLabelsOverlay: boolean;
  s2Enabled: boolean;
  s2Opacity: number;
  layers: LayerToggles;

  // Focus & inspection
  alertFilter: AlertFilterMode;
  selection: Selection | null;
  focusedAlert: FusionAlert | null;
  dossierDismissed: boolean;
  watchlistOpen: boolean;
  dossier: AreaDossierResponse | null;
  dossierLoading: boolean;
  entityDetail: EntityDetailResponse | null;
  entityDetailLoading: boolean;
  artifact: ArtifactResponse | null;
  artifactLoading: boolean;
  artifactError: string | null;
  hoverTooltip: HoverTooltip | null;

  // Live SSE streaming state
  livePush: boolean;
  streamTick: number;
  liveClockMs: number;
  trackAgeMap: Record<string, { ageSec: number | null; extrapSec: number; isExtrapolated: boolean; isStale: boolean; maxExtrapSec: number }>;

  // Live API data
  health: HealthResponse | null;
  aois: AoiInfo[];
  snapshot: SnapshotResponse | null;
  vectors: FeatureCollection | null;
  vectorCounts: Record<string, number>;
  orbits: OrbitSat[];
  weather: WeatherPoint[];
  sarScenes: SarScene[];
  sarDetections: SarDetection[];
  s2Scene: ImageryScene | null;
  intelFeed: IntelFeedResponse | null;
  alerts: FusionAlert[];
  alertMeta: { activeV2: number; legacyV1: number };
  hotspots: HotspotItem[];
  conclusions: ConclusionItem[];
  verdicts: VerdictItem[];
  sources: SourceInfo[];
  connectorHealth: ConnectorHealthItem[];
  signalDomains: DomainGroupItem[];
  coreHealth: ConnectorHealthItem[];
  contextConnectors: ConnectorHealthItem[];
  signalGates: ConnectorHealthItem[];
  optionalConnectors: ConnectorHealthItem[];
  plannedDomains: DomainGroupItem[];
  extraLayers: ExtraLayersResponse | null;
  viewportAircraft: AdsbAircraft[];
  graphData: GraphResponse | null;
  macroData: MacroResponse | null;
  isFetching: boolean;
  apiError: string | null;
  bootstrapped: boolean;

  // Actions
  setWorkspace: (w: WorkspaceMode) => void;
  setLayerDockOpen: (open: boolean) => void;
  setInspectorOpen: (open: boolean) => void;
  setInspectorTab: (tab: "detail" | "dossier") => void;
  setCommandPaletteOpen: (open: boolean) => void;
  setTV: (tV: string | ((prev: string) => string)) => void;
  setTK: (tK: string | ((prev: string) => string)) => void;
  setLockTk: (lock: boolean) => void;
  setPlaying: (playing: boolean | ((prev: boolean) => boolean)) => void;
  setTrackWindowMin: (min: number) => void;
  setEventWindowMode: (mode: "all" | "1" | "7" | "30") => void;
  setSelectedAoi: (aoiId: string) => void;
  setActivePresetId: (id: string | null) => void;
  setGlobalScope: (global: boolean) => void;
  setViewState: (vs: ViewState | ((prev: ViewState) => ViewState)) => void;
  setBasemap: (b: BasemapMode) => void;
  setShowLabelsOverlay: (show: boolean) => void;
  setS2Enabled: (enabled: boolean) => void;
  setS2Opacity: (opacity: number) => void;
  toggleLayer: (key: keyof LayerToggles) => void;
  setAlertFilter: (mode: AlertFilterMode) => void;
  cycleAlertFilter: () => void;
  setSelection: (sel: Selection | null, openInspector?: boolean) => void;
  setFocusedAlert: (alert: FusionAlert | null) => void;
  setDossierDismissed: (dismissed: boolean) => void;
  setWatchlistOpen: (open: boolean) => void;
  clearFocus: () => void;
  setHoverTooltip: (tip: HoverTooltip | null) => void;
  setArtifactState: (s: {
    artifact?: ArtifactResponse | null;
    artifactLoading?: boolean;
    artifactError?: string | null;
  }) => void;
  setDossierState: (s: {
    dossier?: AreaDossierResponse | null;
    dossierLoading?: boolean;
  }) => void;
  setEntityDetailState: (s: {
    entityDetail?: EntityDetailResponse | null;
    entityDetailLoading?: boolean;
  }) => void;
  setLivePush: (on: boolean | ((prev: boolean) => boolean)) => void;
  bumpStreamTick: () => void;
  setLiveClockMs: (ms: number) => void;
  setTrackAgeMap: (
    m: Record<
      string,
      {
        ageSec: number | null;
        extrapSec: number;
        isExtrapolated: boolean;
        isStale: boolean;
        maxExtrapSec: number;
      }
    >
  ) => void;
  setViewportAircraft: (ac: AdsbAircraft[]) => void;
  patchData: (partial: Partial<TerminalState>) => void;
  flyTo: (lat: number, lon: number, zoom?: number, aoiId?: string, enableGlobal?: boolean) => void;
  resetCamera: () => void;
}

export const useTerminalStore = create<TerminalState>((set, get) => ({
  workspace: "globe",
  layerDockOpen: false,
  inspectorOpen: false,
  inspectorTab: "detail",
  commandPaletteOpen: false,

  tV: "2026-12-27T21:33:45Z",
  tK: "2026-12-27T21:34:39Z",
  lockTk: false,
  playing: false,
  trackWindowMin: 120,
  eventWindowMode: "30",

  selectedAoi: "gibraltar_wmed",
  activePresetId: "global",
  globalScope: true,
  viewState: GLOBAL_VIEW,
  basemap: "satellite",
  showLabelsOverlay: true,
  s2Enabled: false,
  s2Opacity: 0.65,

  layers: {
    opensky: false,
    adsbMil: true,
    gpsjam: false,
    ais: false,
    trails: false,
    orbits: true,
    quakes: true,
    gdelt: false,
    globalHazards: false,
    sar: true,
    cyber: true,
    firms: false,
    weather: false,
    uncertaintyRings: false,
    infraCore: false,
    powerPoints: false,
    globalInfra: false,
    cables: false,
    pipelines: false,
    zones: true,
    airspace: true,
    powerLines: false,
    transport: false,
    infraArcs: true,
    eventArcs: false,
    alertBeacons: true,
    h3Hex: false,
    aoiBox: false,
  },

  alertFilter: "all",
  selection: null,
  focusedAlert: null,
  dossierDismissed: false,
  watchlistOpen: false,
  dossier: null,
  dossierLoading: false,
  entityDetail: null,
  entityDetailLoading: false,
  artifact: null,
  artifactLoading: false,
  artifactError: null,
  hoverTooltip: null,

  livePush: true,
  streamTick: 0,
  liveClockMs: Date.now(),
  trackAgeMap: {},

  health: null,
  aois: [],
  snapshot: null,
  vectors: null,
  vectorCounts: {},
  orbits: [],
  weather: [],
  sarScenes: [],
  sarDetections: [],
  s2Scene: null,
  intelFeed: null,
  alerts: [],
  alertMeta: { activeV2: 0, legacyV1: 0 },
  hotspots: [],
  conclusions: [],
  verdicts: [],
  sources: [],
  connectorHealth: [],
  signalDomains: [],
  coreHealth: [],
  contextConnectors: [],
  signalGates: [],
  optionalConnectors: [],
  plannedDomains: [],
  extraLayers: null,
  viewportAircraft: [],
  graphData: null,
  macroData: null,
  isFetching: false,
  apiError: null,
  bootstrapped: false,

  setWorkspace: (workspace) => set({ workspace, hoverTooltip: null }),
  setLayerDockOpen: (layerDockOpen) => set({ layerDockOpen }),
  setInspectorOpen: (inspectorOpen) => set({ inspectorOpen }),
  setInspectorTab: (inspectorTab) => set({ inspectorTab }),
  setCommandPaletteOpen: (commandPaletteOpen) => set({ commandPaletteOpen }),
  setTV: (tV) =>
    set((s) => {
      const next = typeof tV === "function" ? tV(s.tV) : tV;
      return s.lockTk ? { tV: next, tK: next } : { tV: next };
    }),
  setTK: (tK) => set((s) => ({ tK: typeof tK === "function" ? tK(s.tK) : tK })),
  setLockTk: (lockTk) => set((s) => ({ lockTk, tK: lockTk ? s.tV : s.tK })),
  setPlaying: (playing) =>
    set((s) => ({ playing: typeof playing === "function" ? playing(s.playing) : playing })),
  setTrackWindowMin: (trackWindowMin) => set({ trackWindowMin }),
  setEventWindowMode: (eventWindowMode) => set({ eventWindowMode }),
  setSelectedAoi: (selectedAoi) => set({ selectedAoi }),
  setActivePresetId: (activePresetId) => set({ activePresetId }),
  setGlobalScope: (globalScope) => set({ globalScope }),
  setViewState: (viewState) =>
    set((s) => ({
      viewState: typeof viewState === "function" ? viewState(s.viewState) : viewState,
    })),
  setBasemap: (basemap) => set({ basemap }),
  setShowLabelsOverlay: (showLabelsOverlay) => set({ showLabelsOverlay }),
  setS2Enabled: (s2Enabled) => set({ s2Enabled }),
  setS2Opacity: (s2Opacity) => set({ s2Opacity }),
  toggleLayer: (key) =>
    set((s) => ({ layers: { ...s.layers, [key]: !s.layers[key] } })),
  setAlertFilter: (alertFilter) => set({ alertFilter }),
  cycleAlertFilter: () =>
    set((s) => ({
      alertFilter:
        s.alertFilter === "critical"
          ? "elevated"
          : s.alertFilter === "elevated"
            ? "all"
            : "critical",
    })),
  setSelection: (selection, openInspector = false) =>
    set({
      selection,
      dossierDismissed: selection ? false : get().dossierDismissed,
      inspectorOpen: selection ? openInspector : get().inspectorOpen,
      inspectorTab: selection ? "detail" : get().inspectorTab,
      artifact: null,
      artifactError: null,
      entityDetail: null,
    }),
  setFocusedAlert: (focusedAlert) =>
    set({
      focusedAlert,
      dossierDismissed: focusedAlert ? false : get().dossierDismissed,
    }),
  setDossierDismissed: (dossierDismissed) => set({ dossierDismissed }),
  setWatchlistOpen: (watchlistOpen) => set({ watchlistOpen }),
  clearFocus: () =>
    set({
      selection: null,
      focusedAlert: null,
      dossierDismissed: true,
      artifact: null,
      artifactError: null,
      entityDetail: null,
      inspectorOpen: false,
    }),
  setHoverTooltip: (hoverTooltip) => set({ hoverTooltip }),
  setArtifactState: (s) => set(s),
  setDossierState: (s) => set(s),
  setEntityDetailState: (s) => set(s),
  setLivePush: (livePush) =>
    set((s) => ({
      livePush: typeof livePush === "function" ? livePush(s.livePush) : livePush,
    })),
  bumpStreamTick: () => set((s) => ({ streamTick: s.streamTick + 1 })),
  setLiveClockMs: (liveClockMs) => set({ liveClockMs }),
  setTrackAgeMap: (trackAgeMap) => set({ trackAgeMap }),
  setViewportAircraft: (viewportAircraft) => set({ viewportAircraft }),
  patchData: (partial) => set(partial),
  flyTo: (lat, lon, zoom = 7.5, aoiId, enableGlobal) =>
    set((s) => ({
      workspace: "globe",
      selectedAoi: aoiId ?? s.selectedAoi,
      globalScope: enableGlobal ?? s.globalScope,
      viewState: {
        ...s.viewState,
        latitude: lat,
        longitude: lon,
        zoom: Math.max(s.viewState.minZoom, Math.min(s.viewState.maxZoom, zoom)),
        transitionDuration: 900,
        transitionInterpolator: new FlyToInterpolator({ speed: 1.3 }),
      },
    })),
  resetCamera: () => {
    const { selectedAoi, globalScope } = get();
    const target = globalScope
      ? GLOBAL_VIEW
      : selectedAoi === "baltic_ais"
        ? BALTIC_VIEW
        : GIBRALTAR_VIEW;
    set({
      viewState: {
        ...target,
        transitionDuration: 900,
        transitionInterpolator: new FlyToInterpolator({ speed: 1.3 }),
      },
    });
  },
}));
