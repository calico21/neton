import { useCallback, useEffect, useRef } from "react";
import { FlyToInterpolator } from "@deck.gl/core";
import type { FeatureCollection } from "geojson";
import { BALTIC_VIEW, GIBRALTAR_VIEW, GLOBAL_VIEW, stepIso, toIsoInput } from "../lib/presets";
import { useTerminalStore } from "../store/useTerminalStore";
import type {
  AdsbAircraft,
  AoiInfo,
  AreaDossierResponse,
  ArtifactResponse,
  Bookmark,
  ConclusionItem,
  ConnectorHealthItem,
  DomainGroupItem,
  EntityDetailResponse,
  ExtraLayersResponse,
  FusionAlert,
  GraphResponse,
  HealthResponse,
  HotspotItem,
  ImageryLatestResponse,
  IntelFeedResponse,
  MacroResponse,
  OrbitSat,
  SarDetection,
  SarScene,
  SnapshotResponse,
  SourceInfo,
  VerdictItem,
  WeatherPoint,
} from "../types/api";

export function useNetonData() {
  const store = useTerminalStore();
  const {
    tV,
    tK,
    lockTk,
    playing,
    livePush,
    workspace,
    viewState,
    selectedAoi,
    globalScope,
    trackWindowMin,
    eventWindowMode,
    bootstrapped,
    patchData,
    setViewportAircraft,
    setTV,
    setTK,
    setPlaying,
    setLockTk,
    setSelectedAoi,
    setGlobalScope,
    setViewState,
    setWorkspace,
    setSelection,
    setFocusedAlert,
    setInspectorOpen,
    setInspectorTab,
    setArtifactState,
    setDossierState,
    setEntityDetailState,
    setCommandPaletteOpen,
    clearFocus,
  } = store;

  const effectiveTk = lockTk ? tV : tK;
  const abortRef = useRef<AbortController | null>(null);
  const silentNextRef = useRef(false);

  // Bootstrap once on mount (with automatic retry if API is briefly restarting)
  useEffect(() => {
    let active = true;
    let retryTimer: number | undefined;
    const runBootstrap = () => {
      Promise.all([
        fetch("/api/health").then((r) => {
          if (!r.ok) throw new Error(`Health HTTP ${r.status}`);
          return r.json() as Promise<HealthResponse>;
        }),
        fetch("/api/aois").then((r) => {
          if (!r.ok) throw new Error(`AOIs HTTP ${r.status}`);
          return r.json() as Promise<{ aois: AoiInfo[] }>;
        }),
        fetch("/api/sources").then((r) => {
          if (!r.ok) throw new Error(`Sources HTTP ${r.status}`);
          return r.json() as Promise<{
            sources: SourceInfo[];
            connector_health?: ConnectorHealthItem[];
            domains?: DomainGroupItem[];
            core_health?: ConnectorHealthItem[];
            context_connectors?: ConnectorHealthItem[];
            gates?: ConnectorHealthItem[];
            optional_connectors?: ConnectorHealthItem[];
            planned_domains?: DomainGroupItem[];
          }>;
        }),
      ])
        .then(([h, a, s]) => {
          if (!active) return;
          const ceilIso = (raw: string | null | undefined, fallback: string): string => {
            if (!raw) return fallback;
            const ms = new Date(raw).getTime();
            if (Number.isNaN(ms)) return fallback;
            return new Date(Math.ceil(ms / 1000) * 1000 + 1000).toISOString().slice(0, 19) + "Z";
          };
          const nowIso = toIsoInput(new Date().toISOString());
          const maxTk = ceilIso(h.data_bounds.max_ingested_at, nowIso);
          const maxTv = ceilIso(h.data_bounds.max_event_time, maxTk);
          patchData({
            health: h,
            aois: a.aois ?? [],
            sources: s.sources ?? [],
            connectorHealth: s.connector_health ?? [],
            signalDomains: s.domains ?? [],
            coreHealth: s.core_health ?? [],
            contextConnectors: s.context_connectors ?? [],
            signalGates: s.gates ?? [],
            optionalConnectors: s.optional_connectors ?? [],
            plannedDomains: s.planned_domains ?? [],
            tK: maxTk,
            tV: maxTv,
            bootstrapped: true,
            apiError: null,
          });
        })
        .catch((err: unknown) => {
          if (!active) return;
          patchData({
            apiError: `API reconnecting… (${String(err)})`,
          });
          retryTimer = window.setTimeout(runBootstrap, 3000);
        });
    };
    runBootstrap();
    return () => {
      active = false;
      if (retryTimer !== undefined) window.clearTimeout(retryTimer);
    };
  }, [patchData]);

  const fetchAll = useCallback(async (opts?: { silent?: boolean }) => {
    const isSilent = opts?.silent ?? silentNextRef.current;
    silentNextRef.current = false;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    const { signal } = ctrl;

    if (!isSilent) {
      patchData({ isFetching: true });
    }

    const base = new URLSearchParams({ t_v: tV, t_k: effectiveTk });
    const snapParams = new URLSearchParams({
      t_v: tV,
      t_k: effectiveTk,
      track_window_min: String(trackWindowMin),
    });
    if (!globalScope) snapParams.set("aoi_id", selectedAoi);
    if (eventWindowMode === "all") snapParams.set("all_events_up_to_tv", "true");
    else snapParams.set("event_window_days", eventWindowMode);

    const vecParams = new URLSearchParams({ t_k: effectiveTk });
    if (!globalScope) vecParams.set("aoi_id", selectedAoi);

    try {
      const [
        sRes,
        vRes,
        oRes,
        wRes,
        sarRes,
        imgRes,
        fRes,
        alRes,
        exRes,
        gRes,
        mRes,
        hsRes,
        cRes,
        vdRes,
      ] =
        await Promise.all([
          fetch(`/api/snapshot?${snapParams.toString()}`, { signal }),
          fetch(`/api/vectors?${vecParams.toString()}`, { signal }),
          fetch(`/api/orbits?${base.toString()}`, { signal }),
          fetch(`/api/weather?aoi_id=${encodeURIComponent(selectedAoi)}&${base.toString()}`, {
            signal,
          }),
          fetch(`/api/sar?aoi_id=${encodeURIComponent(selectedAoi)}&${base.toString()}`, {
            signal,
          }),
          fetch(
            `/api/imagery/latest?aoi_id=${encodeURIComponent(selectedAoi)}&t_k=${encodeURIComponent(effectiveTk)}`,
            { signal }
          ),
          fetch(`/api/intel/feed?t_k=${encodeURIComponent(effectiveTk)}&limit=35`, { signal }),
          fetch(`/api/alerts?${base.toString()}&include_suppressed=true&limit=100`, { signal }),
          fetch(`/api/layers/extra?${base.toString()}`, { signal }),
          fetch(`/api/graph?${base.toString()}`, { signal }),
          fetch(`/api/macro?${base.toString()}`, { signal }),
          fetch(`/api/hotspots?t_k=${encodeURIComponent(effectiveTk)}&limit=40`, { signal }),
          fetch(`/api/conclusions?t_k=${encodeURIComponent(effectiveTk)}&limit=40`, { signal }),
          fetch(
            `/api/verdicts?t_v=${encodeURIComponent(tV)}&t_k=${encodeURIComponent(effectiveTk)}&limit=40`,
            { signal }
          ),
        ]);

      if (signal.aborted) return;

      const patch: Partial<ReturnType<typeof useTerminalStore.getState>> = {
        isFetching: false,
      };

      if (sRes.ok) {
        patch.snapshot = (await sRes.json()) as SnapshotResponse;
        patch.apiError = null;
      } else {
        patch.apiError = `Snapshot HTTP ${sRes.status}`;
      }
      if (vRes.ok) {
        const vd = (await vRes.json()) as FeatureCollection & {
          counts_by_layer?: Record<string, number>;
        };
        patch.vectors = vd;
        patch.vectorCounts = vd.counts_by_layer ?? {};
      }
      if (oRes.ok) {
        const od = (await oRes.json()) as { satellites: OrbitSat[] };
        patch.orbits = od.satellites ?? [];
      }
      if (wRes.ok) {
        const wd = (await wRes.json()) as { points: WeatherPoint[] };
        patch.weather = wd.points ?? [];
      }
      if (sarRes.ok) {
        const sd = (await sarRes.json()) as {
          scenes: SarScene[];
          detections: SarDetection[];
        };
        patch.sarScenes = sd.scenes ?? [];
        patch.sarDetections = sd.detections ?? [];
      }
      if (imgRes.ok) {
        const id = (await imgRes.json()) as ImageryLatestResponse;
        patch.s2Scene = id.latest;
      }
      if (fRes.ok) {
        patch.intelFeed = (await fRes.json()) as IntelFeedResponse;
      }
      if (alRes.ok) {
        const ad = (await alRes.json()) as {
          alerts: FusionAlert[];
          active_v2_count?: number;
          legacy_v1_count?: number;
        };
        patch.alerts = ad.alerts ?? [];
        patch.alertMeta = {
          activeV2: ad.active_v2_count ?? (ad.alerts ?? []).filter((a) => !a.suppressed_reason).length,
          legacyV1: ad.legacy_v1_count ?? 0,
        };
      }
      if (exRes.ok) {
        patch.extraLayers = (await exRes.json()) as ExtraLayersResponse;
      }
      if (gRes.ok) {
        patch.graphData = (await gRes.json()) as GraphResponse;
      }
      if (mRes.ok) {
        patch.macroData = (await mRes.json()) as MacroResponse;
      }
      if (hsRes.ok) {
        const hsd = (await hsRes.json()) as { hotspots?: HotspotItem[] };
        patch.hotspots = hsd.hotspots ?? [];
      }
      if (cRes.ok) {
        const cd = (await cRes.json()) as { conclusions?: ConclusionItem[] };
        patch.conclusions = cd.conclusions ?? [];
      }
      if (vdRes.ok) {
        const vdd = (await vdRes.json()) as { verdicts?: VerdictItem[] };
        patch.verdicts = vdd.verdicts ?? [];
      }

      if (!signal.aborted) patchData(patch);
    } catch (err: unknown) {
      if ((err as { name?: string })?.name === "AbortError") return;
      patchData({ isFetching: false, apiError: String(err) });
    }
  }, [tV, effectiveTk, selectedAoi, globalScope, trackWindowMin, eventWindowMode, patchData]);

  useEffect(() => {
    if (!bootstrapped) return;
    const timer = window.setTimeout(() => {
      void fetchAll();
    }, 120);
    return () => window.clearTimeout(timer);
  }, [bootstrapped, fetchAll]);

  // Playback timer
  useEffect(() => {
    if (!playing) return;
    const id = window.setInterval(() => {
      setTV((prev) => stepIso(prev, 5));
    }, 1500);
    return () => window.clearInterval(id);
  }, [playing, setTV]);

  // Silent 15s live refresh for snapshot / extraLayers / alerts when in live mode
  useEffect(() => {
    if (!bootstrapped || !livePush || lockTk || playing) return;
    const id = window.setInterval(async () => {
      const st = useTerminalStore.getState();
      if (!st.livePush || st.lockTk || st.playing) return;
      const nowIso = toIsoInput(new Date().toISOString());
      const base = new URLSearchParams({ t_v: nowIso, t_k: nowIso });
      const snapParams = new URLSearchParams({
        t_v: nowIso,
        t_k: nowIso,
        track_window_min: String(st.trackWindowMin),
      });
      if (!st.globalScope) snapParams.set("aoi_id", st.selectedAoi);
      if (st.eventWindowMode === "all") snapParams.set("all_events_up_to_tv", "true");
      else snapParams.set("event_window_days", st.eventWindowMode);
      try {
        const [sRes, exRes, alRes] = await Promise.all([
          fetch(`/api/snapshot?${snapParams.toString()}`),
          fetch(`/api/layers/extra?${base.toString()}`),
          fetch(`/api/alerts?${base.toString()}&include_suppressed=true&limit=100`),
        ]);
        const patch: Partial<ReturnType<typeof useTerminalStore.getState>> = {};
        if (sRes.ok) {
          patch.snapshot = (await sRes.json()) as SnapshotResponse;
          patch.apiError = null;
        }
        if (exRes.ok) patch.extraLayers = (await exRes.json()) as ExtraLayersResponse;
        if (alRes.ok) {
          const ad = (await alRes.json()) as {
            alerts: FusionAlert[];
            active_v2_count?: number;
            legacy_v1_count?: number;
          };
          patch.alerts = ad.alerts ?? [];
          patch.alertMeta = {
            activeV2:
              ad.active_v2_count ?? (ad.alerts ?? []).filter((a) => !a.suppressed_reason).length,
            legacyV1: ad.legacy_v1_count ?? 0,
          };
        }
        if (Object.keys(patch).length > 0) patchData(patch);
      } catch {
        // Silent background refresh — ignore transient errors
      }
    }, 15_000);
    return () => window.clearInterval(id);
  }, [bootstrapped, livePush, lockTk, playing, patchData]);

  // Debounced worldwide on-zoom live ADS-B viewport fetch (refreshes every 10s while zoomed in)
  useEffect(() => {
    if (!bootstrapped || workspace !== "globe" || !livePush || lockTk || playing) return;
    if (viewState.zoom < 4.2) {
      setViewportAircraft([]);
      return;
    }

    let cancelled = false;
    let ctrl: AbortController | null = null;
    let pollTimer: number | undefined;

    const doFetch = () => {
      ctrl?.abort();
      ctrl = new AbortController();
      const params = new URLSearchParams({
        lat: viewState.latitude.toFixed(3),
        lon: viewState.longitude.toFixed(3),
        dist_nm: "250",
      });
      fetch(`/api/live/viewport?${params.toString()}`, { signal: ctrl.signal })
        .then((r) => (r.ok ? (r.json() as Promise<{ aircraft?: AdsbAircraft[] }>) : null))
        .then((d) => {
          if (!cancelled && d && Array.isArray(d.aircraft)) {
            setViewportAircraft(d.aircraft);
          }
        })
        .catch(() => {
          // Aborted or offline — keep previous aircraft
        });
    };

    const debounceTimer = window.setTimeout(() => {
      doFetch();
      pollTimer = window.setInterval(doFetch, 10_000);
    }, 600);

    return () => {
      cancelled = true;
      ctrl?.abort();
      window.clearTimeout(debounceTimer);
      if (pollTimer !== undefined) window.clearInterval(pollTimer);
    };
  }, [
    bootstrapped,
    workspace,
    livePush,
    lockTk,
    playing,
    viewState.latitude,
    viewState.longitude,
    viewState.zoom,
    setViewportAircraft,
  ]);

  // Global keyboard shortcuts
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const inInput =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);

      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setCommandPaletteOpen(!useTerminalStore.getState().commandPaletteOpen);
        return;
      }
      if (e.key === "Escape") {
        if (useTerminalStore.getState().commandPaletteOpen) {
          setCommandPaletteOpen(false);
        } else if (
          useTerminalStore.getState().selection ||
          useTerminalStore.getState().focusedAlert
        ) {
          clearFocus();
        }
        return;
      }
      if (inInput) return;
      if (e.key === "/") {
        e.preventDefault();
        setCommandPaletteOpen(true);
      } else if (e.key === "1") {
        setWorkspace("globe");
      } else if (e.key === "2") {
        setWorkspace("graph");
      } else if (e.key === "3") {
        setWorkspace("signals");
      } else if (e.key === "4") {
        setWorkspace("sources");
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [setCommandPaletteOpen, clearFocus, setWorkspace]);

  const loadAreaDossier = useCallback(
    async (lat: number, lon: number, radiusKm = 25) => {
      setInspectorOpen(true);
      setInspectorTab("dossier");
      setDossierState({ dossierLoading: true });
      const params = new URLSearchParams({
        lat: lat.toFixed(4),
        lon: lon.toFixed(4),
        radius_km: String(radiusKm),
        t_v: useTerminalStore.getState().tV,
        t_k: useTerminalStore.getState().lockTk
          ? useTerminalStore.getState().tV
          : useTerminalStore.getState().tK,
      });
      try {
        const resp = await fetch(`/api/area-dossier?${params.toString()}`);
        if (resp.ok) {
          const data = (await resp.json()) as AreaDossierResponse;
          setDossierState({ dossier: data, dossierLoading: false });
        } else {
          setDossierState({ dossierLoading: false });
        }
      } catch {
        setDossierState({ dossierLoading: false });
      }
    },
    [setInspectorOpen, setInspectorTab, setDossierState]
  );

  const inspectArtifact = useCallback(
    async (
      sha256: string | null | undefined,
      opts?: { csvRow?: number; featureIndex?: number }
    ) => {
      if (!sha256) return;
      setArtifactState({ artifact: null, artifactLoading: true, artifactError: null });
      const st = useTerminalStore.getState();
      const tkNow = st.lockTk ? st.tV : st.tK;
      const params = new URLSearchParams({ t_k: tkNow });
      if (typeof opts?.csvRow === "number") params.set("row_index", String(opts.csvRow));
      if (typeof opts?.featureIndex === "number")
        params.set("feature_index", String(opts.featureIndex));
      try {
        const resp = await fetch(`/api/artifacts/${sha256}?${params.toString()}`);
        if (!resp.ok) {
          setArtifactState({
            artifactLoading: false,
            artifactError: `Bronze HTTP ${resp.status}`,
          });
        } else {
          const art = (await resp.json()) as ArtifactResponse;
          setArtifactState({ artifact: art, artifactLoading: false, artifactError: null });
        }
      } catch (err: unknown) {
        setArtifactState({ artifactLoading: false, artifactError: String(err) });
      }
    },
    [setArtifactState]
  );

  const loadEntityDetail = useCallback(
    async (entityId: string) => {
      setEntityDetailState({ entityDetail: null, entityDetailLoading: true });
      const st = useTerminalStore.getState();
      const tkNow = st.lockTk ? st.tV : st.tK;
      try {
        const resp = await fetch(
          `/api/entities/${encodeURIComponent(entityId)}?t_v=${encodeURIComponent(st.tV)}&t_k=${encodeURIComponent(tkNow)}`
        );
        if (resp.ok) {
          const data = (await resp.json()) as EntityDetailResponse;
          setEntityDetailState({ entityDetail: data, entityDetailLoading: false });
        } else {
          setEntityDetailState({ entityDetailLoading: false });
        }
      } catch {
        setEntityDetailState({ entityDetailLoading: false });
      }
    },
    [setEntityDetailState]
  );

  const jumpToBookmark = useCallback(
    (bm: Bookmark) => {
      setPlaying(false);
      setLockTk(false);
      setSelectedAoi(bm.aoi_id);
      store.setActivePresetId(bm.aoi_id);
      setGlobalScope(false);
      setTV(toIsoInput(bm.t_v));
      setTK(toIsoInput(bm.t_k));
      setWorkspace("globe");
      const target = bm.aoi_id === "baltic_ais" ? BALTIC_VIEW : GIBRALTAR_VIEW;
      setViewState({
        ...target,
        transitionDuration: 900,
        transitionInterpolator: new FlyToInterpolator({ speed: 1.3 }),
      });
    },
    [setPlaying, setLockTk, setSelectedAoi, setGlobalScope, setTV, setTK, setWorkspace, setViewState]
  );

  const focusAlertOnGlobe = useCallback(
    (al: FusionAlert) => {
      setFocusedAlert(al);
      setSelection({ kind: "alert", data: al }, true);
      setInspectorTab("detail");
      setInspectorOpen(true);
      if (al.lat !== null && al.lon !== null) {
        const isBaltic = al.lat > 56 && al.lon > 18 && al.lon < 32;
        if (isBaltic) {
          setSelectedAoi("baltic_ais");
          setGlobalScope(false);
        } else {
          setGlobalScope(true);
        }
        setViewState({
          latitude: al.lat,
          longitude: al.lon,
          zoom: al.alert_type === "sanctioned_or_dark_vessel" ? 8.4 : 6.0,
          minZoom: 0.8,
          maxZoom: 14,
          transitionDuration: 900,
          transitionInterpolator: new FlyToInterpolator({ speed: 1.3 }),
        });
      } else {
        setViewState({
          ...GLOBAL_VIEW,
          transitionDuration: 900,
          transitionInterpolator: new FlyToInterpolator({ speed: 1.3 }),
        });
      }
      setWorkspace("globe");
    },
    [
      setFocusedAlert,
      setSelection,
      setInspectorTab,
      setInspectorOpen,
      setWorkspace,
      setSelectedAoi,
      setGlobalScope,
      setViewState,
    ]
  );

  const syncLive = useCallback((silent = false) => {
    const now = toIsoInput(new Date().toISOString());
    if (silent) silentNextRef.current = true;
    setPlaying(false);
    setLockTk(false);
    setTV(now);
    setTK(now);
  }, [setPlaying, setLockTk, setTV, setTK]);

  return {
    effectiveTk,
    fetchAll,
    loadAreaDossier,
    inspectArtifact,
    loadEntityDetail,
    jumpToBookmark,
    focusAlertOnGlobe,
    syncLive,
  };
}
