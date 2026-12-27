import { useCallback, useEffect, useMemo, useState } from "react";
import { DeckGL } from "@deck.gl/react";
import { GlobeView } from "@deck.gl/core";
import type { LayersList, PickingInfo } from "@deck.gl/core";
import {
  ArcLayer,
  BitmapLayer,
  GeoJsonLayer,
  IconLayer,
  PathLayer,
  ScatterplotLayer,
  TextLayer,
} from "@deck.gl/layers";
import { H3HexagonLayer, TileLayer } from "@deck.gl/geo-layers";
import { feature } from "topojson-client";
import type { Topology, GeometryCollection } from "topojson-specification";
import type { Feature, FeatureCollection } from "geojson";
import worldAtlas from "world-atlas/countries-50m.json";
import { getEntityIcon, ICONS } from "./icons";
import type {
  AoiInfo,
  AreaDossierResponse,
  ArtifactResponse,
  BasemapMode,
  Bookmark,
  EntityItem,
  EventEntityLinkItem,
  EventItem,
  EventLinkItem,
  ExtraLayersResponse,
  FusionAlert,
  HealthResponse,
  ImageryLatestResponse,
  ImageryScene,
  IntelFeedResponse,
  OrbitSat,
  SarDetection,
  Selection,
  SnapshotResponse,
  SourceInfo,
  TrackItem,
  WeatherPoint,
} from "./types";

const COUNTRIES_GEOJSON = feature(
  worldAtlas as unknown as Topology<{ countries: GeometryCollection }>,
  (worldAtlas as unknown as Topology<{ countries: GeometryCollection }>).objects.countries
) as unknown as FeatureCollection;

const ESRI_IMAGERY_URL =
  "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}";
const ESRI_LABELS_URL =
  "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}";
const CARTO_DARK_URL = "https://basemaps.cartocdn.com/dark_all/{z}/{x}/{y}.png";
const CARTO_LABELS_URL = "https://basemaps.cartocdn.com/dark_only_labels/{z}/{x}/{y}.png";

const GIBRALTAR_VIEW = {
  longitude: -5.45,
  latitude: 36.02,
  zoom: 9.0,
  minZoom: 0.8,
  maxZoom: 14,
};

const IBERIA_VIEW = {
  longitude: -4.2,
  latitude: 38.8,
  zoom: 4.8,
  minZoom: 0.8,
  maxZoom: 14,
};

const BALTIC_VIEW = {
  longitude: 23.8,
  latitude: 60.4,
  zoom: 6.4,
  minZoom: 0.8,
  maxZoom: 14,
};

const GLOBAL_ORBIT_VIEW = {
  longitude: 5.0,
  latitude: 24.0,
  zoom: 1.5,
  minZoom: 0.8,
  maxZoom: 14,
};

const EU_MILAIR_VIEW = { longitude: 6.5, latitude: 49.5, zoom: 4.5, minZoom: 0.8, maxZoom: 14 };
const HORMUZ_VIEW = { longitude: 56.2, latitude: 26.3, zoom: 6.5, minZoom: 0.8, maxZoom: 14 };
const SUEZ_VIEW = { longitude: 37.5, latitude: 21.5, zoom: 4.5, minZoom: 0.8, maxZoom: 14 };
const TAIWAN_VIEW = { longitude: 120.4, latitude: 23.9, zoom: 6.2, minZoom: 0.8, maxZoom: 14 };
const BLACK_SEA_VIEW = { longitude: 34.0, latitude: 42.5, zoom: 5.0, minZoom: 0.8, maxZoom: 14 };

const CAMERA_PRESETS = [
  { id: "global", label: "Orbits", aoi: "gibraltar_wmed", view: GLOBAL_ORBIT_VIEW },
  { id: "iberia", label: "Iberia/WMed", aoi: "gibraltar_wmed", view: IBERIA_VIEW },
  { id: "gibraltar_wmed", label: "Gibraltar", aoi: "gibraltar_wmed", view: GIBRALTAR_VIEW },
  { id: "eu_core", label: "EU MilAir", aoi: "eu_core", view: EU_MILAIR_VIEW },
  { id: "baltic_ais", label: "Baltic AIS", aoi: "baltic_ais", view: BALTIC_VIEW },
  { id: "hormuz_gulf", label: "Hormuz", aoi: "hormuz_gulf", view: HORMUZ_VIEW },
  { id: "suez_red_sea", label: "Suez/Red", aoi: "suez_red_sea", view: SUEZ_VIEW },
  { id: "taiwan_strait", label: "Taiwan", aoi: "taiwan_strait", view: TAIWAN_VIEW },
  { id: "black_sea_east_med", label: "Black Sea", aoi: "black_sea_east_med", view: BLACK_SEA_VIEW },
] as const;

const OCEAN_SPHERE = {
  type: "Feature" as const,
  properties: {},
  geometry: {
    type: "Polygon" as const,
    coordinates: [[[-180, -85], [180, -85], [180, 85], [-180, 85], [-180, -85]]],
  },
};

const EMERGENCY_SQUAWKS = new Set(["7500", "7600", "7700"]);
const MAJOR_NODE_NAMES = new Set([
  "Port of Algeciras",
  "Tangier Med Port",
  "Port of Ceuta",
  "Strait of Gibraltar TSS Center",
  "Gibraltar International Airport",
  "Royal Air Force Gibraltar",
  "Port of Helsinki",
  "Port of Turku",
]);

function toIsoInput(iso: string): string {
  return iso.slice(0, 19) + "Z";
}

function stepIso(iso: string, deltaMinutes: number): string {
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return new Date(dt.getTime() + deltaMinutes * 60_000).toISOString().slice(0, 19) + "Z";
}

function formatFlightLevel(altM: number | null): string {
  if (altM === null) return "SFC";
  const fl = Math.round((altM * 3.28084) / 100);
  return fl >= 100 ? `FL${fl}` : `${Math.round(altM)}m`;
}

export function App() {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [aois, setAois] = useState<AoiInfo[]>([]);
  const [selectedAoi, setSelectedAoi] = useState<string>("gibraltar_wmed");
  const [basemap, setBasemap] = useState<BasemapMode>("satellite");
  const [showLabelsOverlay, setShowLabelsOverlay] = useState<boolean>(true);
  const [s2Scene, setS2Scene] = useState<ImageryScene | null>(null);
  const [s2Enabled, setS2Enabled] = useState<boolean>(true);
  const [s2Opacity, setS2Opacity] = useState<number>(0.6);
  const [railCollapsed, setRailCollapsed] = useState<boolean>(false);
  const [drawerOpen, setDrawerOpen] = useState<boolean>(false);
  const [drawerTab, setDrawerTab] = useState<"inspector" | "dossier" | "alerts" | "feed" | "sources">("inspector");

  const [tV, setTV] = useState<string>("2026-12-27T09:40:00Z");
  const [tK, setTK] = useState<string>("2026-12-27T09:50:00Z");
  const [lockTk, setLockTk] = useState<boolean>(false);
  const [trackWindowMin, setTrackWindowMin] = useState<number>(60);
  const [eventWindowMode, setEventWindowMode] = useState<"all" | "1" | "7" | "30">("7");
  const [playing, setPlaying] = useState<boolean>(false);
  const [hoveredGeomId, setHoveredGeomId] = useState<string | null>(null);
  const [focusedAlert, setFocusedAlert] = useState<FusionAlert | null>(null);

  const [snapshot, setSnapshot] = useState<SnapshotResponse | null>(null);
  const [vectors, setVectors] = useState<FeatureCollection | null>(null);
  const [vectorCounts, setVectorCounts] = useState<Record<string, number>>({});
  const [orbits, setOrbits] = useState<OrbitSat[]>([]);
  const [weather, setWeather] = useState<WeatherPoint[]>([]);
  const [sarDetections, setSarDetections] = useState<SarDetection[]>([]);
  const [intelFeed, setIntelFeed] = useState<IntelFeedResponse | null>(null);
  const [dossier, setDossier] = useState<AreaDossierResponse | null>(null);
  const [alerts, setAlerts] = useState<FusionAlert[]>([]);
  const [sources, setSources] = useState<SourceInfo[]>([]);
  const [extraLayers, setExtraLayers] = useState<ExtraLayersResponse | null>(null);

  const [apiError, setApiError] = useState<string | null>(null);
  const [viewState, setViewState] = useState(GIBRALTAR_VIEW);
  const [selection, setSelection] = useState<Selection | null>(null);
  const [artifact, setArtifact] = useState<ArtifactResponse | null>(null);
  const [artifactError, setArtifactError] = useState<string | null>(null);
  const [copiedSha, setCopiedSha] = useState<boolean>(false);
  const [hoverInfo, setHoverInfo] = useState<{ x: number; y: number; text: string } | null>(null);

  const [layers, setLayers] = useState({
    opensky: true,
    adsbMil: true,
    gpsjam: true,
    ais: true,
    trails: true,
    orbits: true,
    quakes: true,
    gdelt: true,
    firms: true,
    sar: true,
    cyber: true,
    uncertaintyRings: false,
    cables: true,
    pipelines: true,
    powerLines: false,
    transport: false,
    zones: true,
    infraCore: true,
    powerPoints: false,
    weather: true,
    infraArcs: true,
    eventArcs: true,
    h3Hex: false,
    aoiBox: true,
  });

  const toggle = (k: keyof typeof layers) => setLayers((p) => ({ ...p, [k]: !p[k] }));
  const effectiveTk = lockTk ? tV : tK;

  useEffect(() => {
    let active = true;
    Promise.all([
      fetch("/api/health").then((r) => r.json() as Promise<HealthResponse>),
      fetch("/api/aois").then((r) => r.json() as Promise<{ aois: AoiInfo[] }>),
    ])
      .then(([h, a]) => {
        if (!active) return;
        setHealth(h);
        setAois(a.aois);
        if (h.data_bounds.max_ingested_at) {
          setTK(toIsoInput(h.data_bounds.max_ingested_at));
        }
        const bm =
          h.timeline_bookmarks.find((b) => b.id === "latest_opensky") ??
          h.timeline_bookmarks[h.timeline_bookmarks.length - 1];
        if (bm) setTV(toIsoInput(bm.t_v));
      })
      .catch((err: unknown) => {
        if (active) setApiError(`API bootstrap failed: ${String(err)}`);
      });
    return () => {
      active = false;
    };
  }, []);

  const fetchAll = useCallback(async () => {
    const base = new URLSearchParams({ t_v: tV, t_k: effectiveTk });
    const snapParams = new URLSearchParams({
      t_v: tV,
      t_k: effectiveTk,
      aoi_id: selectedAoi,
      track_window_min: String(trackWindowMin),
    });
    if (eventWindowMode === "all") snapParams.set("all_events_up_to_tv", "true");
    else snapParams.set("event_window_days", eventWindowMode);

    try {
      const [sRes, vRes, oRes, wRes, sarRes, imgRes, fRes, alRes, srcRes, exRes] = await Promise.all([
        fetch(`/api/snapshot?${snapParams.toString()}`),
        fetch(`/api/vectors?aoi_id=${encodeURIComponent(selectedAoi)}&t_k=${encodeURIComponent(effectiveTk)}`),
        fetch(`/api/orbits?${base.toString()}`),
        fetch(`/api/weather?aoi_id=${encodeURIComponent(selectedAoi)}&${base.toString()}`),
        fetch(`/api/sar?aoi_id=${encodeURIComponent(selectedAoi)}&${base.toString()}`),
        fetch(`/api/imagery/latest?aoi_id=${encodeURIComponent(selectedAoi)}&t_k=${encodeURIComponent(effectiveTk)}`),
        fetch(`/api/intel/feed?t_k=${encodeURIComponent(effectiveTk)}&limit=25`),
        fetch(`/api/alerts?${base.toString()}&include_suppressed=true`),
        fetch(`/api/sources`),
        fetch(`/api/layers/extra?${base.toString()}`),
      ]);
      if (sRes.ok) {
        setSnapshot((await sRes.json()) as SnapshotResponse);
        setApiError(null);
      } else {
        setApiError(`Snapshot HTTP ${sRes.status}`);
      }
      if (vRes.ok) {
        const vd = (await vRes.json()) as FeatureCollection & { counts_by_layer?: Record<string, number> };
        setVectors(vd);
        setVectorCounts(vd.counts_by_layer ?? {});
      }
      if (oRes.ok) {
        const od = (await oRes.json()) as { satellites: OrbitSat[] };
        setOrbits(od.satellites ?? []);
      }
      if (wRes.ok) {
        const wd = (await wRes.json()) as { points: WeatherPoint[] };
        setWeather(wd.points ?? []);
      }
      if (sarRes.ok) {
        const sd = (await sarRes.json()) as { detections: SarDetection[] };
        setSarDetections(sd.detections ?? []);
      }
      if (imgRes.ok) {
        const id = (await imgRes.json()) as ImageryLatestResponse;
        setS2Scene(id.latest);
      }
      if (fRes.ok) {
        setIntelFeed((await fRes.json()) as IntelFeedResponse);
      }
      if (alRes.ok) {
        const ad = (await alRes.json()) as { alerts: FusionAlert[] };
        setAlerts(ad.alerts ?? []);
      }
      if (srcRes.ok) {
        const sd2 = (await srcRes.json()) as { sources: SourceInfo[] };
        setSources(sd2.sources ?? []);
      }
      if (exRes.ok) {
        setExtraLayers((await exRes.json()) as ExtraLayersResponse);
      }
    } catch (err: unknown) {
      setApiError(String(err));
    }
  }, [tV, effectiveTk, selectedAoi, trackWindowMin, eventWindowMode]);

  useEffect(() => {
    const timer = window.setTimeout(() => void fetchAll(), 120);
    return () => window.clearTimeout(timer);
  }, [fetchAll]);

  useEffect(() => {
    if (!playing) return;
    const id = window.setInterval(() => {
      setTV((prev) => {
        const next = stepIso(prev, 5);
        if (lockTk) setTK(next);
        return next;
      });
    }, 1500);
    return () => window.clearInterval(id);
  }, [playing, lockTk]);

  const loadAreaDossier = async (lat: number, lon: number) => {
    setDrawerOpen(true);
    setDrawerTab("dossier");
    const params = new URLSearchParams({
      lat: lat.toFixed(4),
      lon: lon.toFixed(4),
      radius_km: "25",
      t_v: tV,
      t_k: effectiveTk,
    });
    const resp = await fetch(`/api/area-dossier?${params.toString()}`);
    if (resp.ok) setDossier((await resp.json()) as AreaDossierResponse);
  };

  const inspectArtifact = async (sha256: string | null, ev?: EventItem) => {
    if (!sha256) return;
    setArtifact(null);
    setArtifactError(null);
    setCopiedSha(false);
    const params = new URLSearchParams({ t_k: effectiveTk });
    if (ev?.provenance_locator) {
      const loc = ev.provenance_locator;
      if (typeof loc.csv_row === "number") params.set("row_index", String(loc.csv_row));
      if (typeof loc.json_path === "string") {
        const match = /\[(\d+)\]/.exec(loc.json_path);
        if (match) params.set("feature_index", match[1]);
      }
    }
    const resp = await fetch(`/api/artifacts/${sha256}?${params.toString()}`);
    if (!resp.ok) setArtifactError(`HTTP ${resp.status}`);
    else setArtifact((await resp.json()) as ArtifactResponse);
  };

  const jumpToBookmark = (bm: Bookmark) => {
    setPlaying(false);
    setSelectedAoi(bm.aoi_id);
    setTV(toIsoInput(bm.t_v));
    setTK(toIsoInput(bm.t_k));
    if (bm.aoi_id === "baltic_ais") setViewState(BALTIC_VIEW);
    else setViewState(GIBRALTAR_VIEW);
  };

  const visibleEvents = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.events.filter((e) => {
      if (e.lat === null || e.lon === null) return false;
      if (e.source_id === "usgs_eq" || e.source_id === "ign_eq") return layers.quakes;
      if (e.source_id === "gdelt_events") return layers.gdelt;
      if (e.source_id === "nasa_firms") return layers.firms;
      if (e.event_type === "cyber_outage" || e.event_type === "internet_outage") return layers.cyber;
      return true;
    });
  }, [snapshot, layers]);

  const coarseEvents = useMemo(
    () => visibleEvents.filter((e) => e.geo_precision === "country" || e.geo_precision === "admin1"),
    [visibleEvents]
  );

  const visibleEntities = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.entities.filter((e) => {
      const isPower = e.entity_type === "power_plant" || e.entity_type === "substation";
      return isPower ? layers.powerPoints : layers.infraCore;
    });
  }, [snapshot, layers.infraCore, layers.powerPoints]);

  const visibleTracks = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.tracks.filter((tr) => (tr.kind === "aircraft" ? layers.opensky : layers.ais));
  }, [snapshot, layers.opensky, layers.ais]);

  const filteredVectorFeatures = useMemo(() => {
    if (!vectors) return [];
    return vectors.features.filter((f: Feature) => {
      const lt = String((f.properties as Record<string, unknown> | null)?.layer_type ?? "");
      if (lt === "submarine_cable") return layers.cables;
      if (lt === "pipeline") return layers.pipelines;
      if (lt === "power_line") return layers.powerLines;
      if (lt === "rail" || lt === "highway") return layers.transport;
      if (lt === "anchorage" || lt === "military_zone") return layers.zones;
      return false;
    });
  }, [vectors, layers.cables, layers.pipelines, layers.powerLines, layers.transport, layers.zones]);

  const aoiBoxFeature = useMemo(() => {
    const aoi = aois.find((a) => a.aoi_id === selectedAoi);
    if (!aoi) return null;
    const [minLon, minLat, maxLon, maxLat] = aoi.bbox;
    return {
      type: "Feature" as const,
      properties: {},
      geometry: {
        type: "Polygon" as const,
        coordinates: [[[minLon, minLat], [maxLon, minLat], [maxLon, maxLat], [minLon, maxLat], [minLon, minLat]]],
      },
    };
  }, [aois, selectedAoi]);

  const h3Counts = useMemo(() => {
    const map = new Map<string, number>();
    for (const e of visibleEvents) if (e.h3_r5) map.set(e.h3_r5, (map.get(e.h3_r5) ?? 0) + 1);
    for (const tr of visibleTracks) if (tr.h3_r5) map.set(tr.h3_r5, (map.get(tr.h3_r5) ?? 0) + 1);
    return Array.from(map.entries()).map(([hex, count]) => ({ hex, count }));
  }, [visibleEvents, visibleTracks]);

  const globeView = useMemo(() => new GlobeView({ id: "globe", resolution: 10 }), []);

  const deckLayers = useMemo<LayersList>(() => {
    const out: LayersList = [];

    if (basemap === "satellite" || basemap === "dark") {
      const tileUrl = basemap === "satellite" ? ESRI_IMAGERY_URL : CARTO_DARK_URL;
      const labelsUrl = basemap === "satellite" ? ESRI_LABELS_URL : CARTO_LABELS_URL;
      out.push(
        new TileLayer({
          id: `basemap-${basemap}`,
          data: tileUrl,
          minZoom: 0,
          maxZoom: 16,
          tileSize: 256,
          renderSubLayers: (props) => {
            const [[west, south], [east, north]] = props.tile.boundingBox;
            return new BitmapLayer(props, { data: undefined, image: props.data, bounds: [west, south, east, north] });
          },
        })
      );
      if (showLabelsOverlay) {
        out.push(
          new TileLayer({
            id: `labels-${basemap}`,
            data: labelsUrl,
            minZoom: 0,
            maxZoom: 16,
            tileSize: 256,
            opacity: basemap === "satellite" ? 0.45 : 0.65,
            renderSubLayers: (props) => {
              const [[west, south], [east, north]] = props.tile.boundingBox;
              return new BitmapLayer(props, { data: undefined, image: props.data, bounds: [west, south, east, north] });
            },
          })
        );
      }
    } else {
      out.push(
        new GeoJsonLayer({ id: "ocean", data: OCEAN_SPHERE, filled: true, stroked: false, getFillColor: [6, 14, 24, 255] }),
        new GeoJsonLayer({ id: "land", data: COUNTRIES_GEOJSON, filled: true, stroked: true, getFillColor: [18, 29, 42, 255], getLineColor: [68, 104, 138, 200], lineWidthMinPixels: 1 })
      );
    }

    if (s2Enabled && s2Scene) {
      out.push(
        new BitmapLayer({
          id: `s2-${s2Scene.scene_id}`,
          image: `/api/imagery/${s2Scene.artifact_id}/image?t_k=${encodeURIComponent(effectiveTk)}`,
          bounds: s2Scene.bbox,
          opacity: s2Opacity,
        })
      );
    }

    const isFocused = selection !== null || focusedAlert !== null;
    const dim = (activeMatch: boolean) => (!isFocused || activeMatch ? 1.0 : 0.2);

    if (filteredVectorFeatures.length > 0) {
      out.push(
        new GeoJsonLayer({
          id: "infra-vectors",
          data: { type: "FeatureCollection", features: filteredVectorFeatures },
          filled: true,
          stroked: true,
          getFillColor: (f) => {
            const lt = String((f.properties as Record<string, unknown> | null)?.layer_type ?? "");
            if (lt === "military_zone") return [244, 63, 94, Math.round(32 * dim(false))];
            if (lt === "anchorage") return [56, 189, 248, Math.round(28 * dim(false))];
            return [0, 0, 0, 0];
          },
          getLineColor: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const lt = String(p?.layer_type ?? "");
            const gid = String(p?.geom_id ?? "");
            const isHov = hoveredGeomId !== null && gid === hoveredGeomId;
            if (lt === "submarine_cable") {
              return isHov ? [34, 211, 238, 245] : [34, 211, 238, Math.round(77 * dim(false))];
            }
            if (lt === "pipeline") {
              return isHov ? [251, 191, 36, 245] : [245, 158, 11, Math.round(140 * dim(false))];
            }
            if (lt === "power_line") return [253, 224, 71, Math.round(140 * dim(false))];
            if (lt === "military_zone") return [244, 63, 94, Math.round(170 * dim(false))];
            if (lt === "anchorage") return [56, 189, 248, Math.round(150 * dim(false))];
            if (lt === "rail") return [167, 139, 250, Math.round(145 * dim(false))];
            return [148, 163, 184, Math.round(115 * dim(false))];
          },
          getLineWidth: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const lt = String(p?.layer_type ?? "");
            const gid = String(p?.geom_id ?? "");
            if (hoveredGeomId !== null && gid === hoveredGeomId) return 2.8;
            return lt === "submarine_cable" ? 1.0 : 1.5;
          },
          lineWidthMinPixels: 1,
          updateTriggers: { getLineColor: [hoveredGeomId, isFocused], getLineWidth: [hoveredGeomId] },
          pickable: true,
          onHover: (info: PickingInfo<Feature>) => {
            const p = info.object?.properties as Record<string, unknown> | undefined;
            setHoveredGeomId(p ? String(p.geom_id ?? "") : null);
            setHoverInfo(p ? { x: info.x, y: info.y, text: `${String(p.name ?? p.layer_type)}\n[${String(p.layer_type)}]` } : null);
          },
        })
      );
    }

    if (layers.aoiBox && aoiBoxFeature) {
      out.push(new GeoJsonLayer({ id: "aoi-box", data: aoiBoxFeature, filled: false, stroked: true, getLineColor: [56, 189, 248, 185], lineWidthMinPixels: 1.5 }));
    }

    if (layers.h3Hex && h3Counts.length > 0) {
      out.push(new H3HexagonLayer<{ hex: string; count: number }>({ id: "h3-hex", data: h3Counts, getHexagon: (d) => d.hex, getFillColor: (d) => [56, 189, 248, Math.min(130, 30 + d.count * 20)], getLineColor: [56, 189, 248, 160], lineWidthMinPixels: 1, extruded: false }));
    }

    if (layers.uncertaintyRings && coarseEvents.length > 0) {
      out.push(new ScatterplotLayer<EventItem>({ id: "coarse-rings", data: coarseEvents, getPosition: (d) => [d.lon as number, d.lat as number], getRadius: (d) => Math.min(d.geo_radius_m ?? 75_000, 120_000), filled: false, stroked: true, getLineColor: [245, 158, 11, 150], lineWidthMinPixels: 1.5 }));
    }

    if (layers.weather && weather.length > 0 && viewState.zoom >= 5.5) {
      out.push(
        new IconLayer<WeatherPoint>({
          id: "weather-wind",
          data: weather,
          opacity: dim(false),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.windArrow,
          getAngle: (d) => -((d.wind_direction_10m_deg ?? 0) + 180),
          getSize: (d) => 16 + Math.min(14, (d.wind_speed_10m_ms ?? 0) * 1.2),
          sizeMinPixels: 14,
          sizeMaxPixels: 28,
          pickable: true,
          onHover: (info: PickingInfo<WeatherPoint>) => {
            if (!info.object) { setHoverInfo(null); return; }
            const w = info.object;
            setHoverInfo({ x: info.x, y: info.y, text: `WIND ${w.wind_speed_10m_ms?.toFixed(1) ?? "?"} m/s @ ${Math.round(w.wind_direction_10m_deg ?? 0)}°\nWAVE ${w.wave_height_m?.toFixed(2) ?? "—"}m · SST ${w.sea_surface_temp_c?.toFixed(1) ?? "—"}°C\nNO2 ${w.no2?.toFixed(1) ?? "—"} · PM2.5 ${w.pm2_5?.toFixed(1) ?? "—"}` });
          },
        })
      );
    }

    if (layers.orbits && orbits.length > 0) {
      const orbitSegs = orbits.flatMap((s) =>
        s.ground_track_segments.map((seg) => ({ name: s.name, seg, constellation: s.constellation }))
      );
      out.push(
        new PathLayer<{ name: string; seg: [number, number][]; constellation: string }>({
          id: "orbit-tracks",
          data: orbitSegs,
          opacity: dim(false),
          getPath: (d) => d.seg,
          getColor: (d) => (d.constellation === "sar" ? [244, 114, 182, 220] : [56, 189, 248, 210]),
          widthMinPixels: viewState.zoom < 4.5 ? 2.4 : 1.8,
        }),
        new ScatterplotLayer<OrbitSat>({
          id: "orbit-footprints",
          data: orbits,
          getPosition: (d) => [d.lon, d.lat],
          getRadius: (d) => d.footprint_radius_m,
          filled: true,
          stroked: true,
          getFillColor: (d) => (d.constellation === "sar" ? [244, 114, 182, 22] : [56, 189, 248, 20]),
          getLineColor: (d) => (d.constellation === "sar" ? [244, 114, 182, 145] : [56, 189, 248, 145]),
          lineWidthMinPixels: 1,
        }),
        new IconLayer<OrbitSat>({
          id: "orbit-sats",
          data: orbits,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.satellite,
          getSize: 28,
          sizeMinPixels: 20,
          sizeMaxPixels: 34,
          pickable: true,
          onHover: (info: PickingInfo<OrbitSat>) => {
            if (!info.object) { setHoverInfo(null); return; }
            const s = info.object;
            setHoverInfo({ x: info.x, y: info.y, text: `${s.name} (NORAD ${s.norad_id})\nalt=${s.alt_km} km · v=${s.vel_kms} km/s` });
          },
        }),
        new TextLayer<OrbitSat>({
          id: "orbit-labels",
          data: orbits,
          getPosition: (d) => [d.lon, d.lat],
          getText: (d) => `${d.name} · ${d.alt_km}km`,
          getSize: 10,
          getColor: [224, 242, 254, 240],
          getBackgroundColor: [3, 10, 20, 185],
          background: true,
          backgroundPadding: [3, 1],
          getPixelOffset: [0, -20],
          fontFamily: "ui-monospace, monospace",
        })
      );
    }

    if (layers.sar && sarDetections.length > 0) {
      out.push(
        new IconLayer<SarDetection>({
          id: "sar-detections",
          data: sarDetections,
          opacity: dim(false),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.sarTarget,
          getSize: 20,
          sizeMinPixels: 14,
          sizeMaxPixels: 24,
          pickable: true,
          onHover: (info: PickingInfo<SarDetection>) => {
            if (!info.object) { setHoverInfo(null); return; }
            const d = info.object;
            setHoverInfo({ x: info.x, y: info.y, text: `SAR CFAR Target\nsnr=${d.snr_db ?? "?"} dB · score=${d.score}\n${d.detector_version}` });
          },
        })
      );
    }

    if (layers.infraArcs && snapshot) {
      out.push(
        new ArcLayer<EventEntityLinkItem>({
          id: "infra-arcs",
          data: snapshot.event_entity_links,
          opacity: dim(selection?.kind === "entity_link" || selection?.kind === "entity" || selection?.kind === "event"),
          getSourcePosition: (d) => d.src_pos,
          getTargetPosition: (d) => d.dst_pos,
          getSourceColor: [244, 63, 94, 225],
          getTargetColor: [56, 189, 248, 225],
          getWidth: (d) => Math.max(1.5, d.score * 3.5),
          getHeight: 0.1,
          pickable: true,
          onClick: (info: PickingInfo<EventEntityLinkItem>) => {
            if (info.object) { setSelection({ kind: "entity_link", data: info.object }); setDrawerTab("inspector"); setDrawerOpen(true); setArtifact(null); }
          },
        })
      );
    }

    if (layers.eventArcs && snapshot) {
      out.push(
        new ArcLayer<EventLinkItem>({
          id: "event-arcs",
          data: snapshot.event_links,
          opacity: dim(selection?.kind === "event_link" || selection?.kind === "event"),
          getSourcePosition: (d) => d.src_pos,
          getTargetPosition: (d) => d.dst_pos,
          getSourceColor: [245, 158, 11, 220],
          getTargetColor: [251, 191, 36, 160],
          getWidth: 2,
          getHeight: 0.12,
          pickable: true,
          onClick: (info: PickingInfo<EventLinkItem>) => {
            if (info.object) { setSelection({ kind: "event_link", data: info.object }); setDrawerTab("inspector"); setDrawerOpen(true); setArtifact(null); }
          },
        })
      );
    }

    if (visibleEntities.length > 0) {
      out.push(
        new IconLayer<EntityItem>({
          id: "osm-infra-icons",
          data: visibleEntities,
          opacity: dim(selection?.kind === "entity"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => getEntityIcon(d.entity_type),
          getSize: (d) => (MAJOR_NODE_NAMES.has(d.name) ? 24 : 18),
          sizeMinPixels: 14,
          sizeMaxPixels: 28,
          pickable: true,
          onClick: (info: PickingInfo<EntityItem>) => {
            if (info.object) { setSelection({ kind: "entity", data: info.object }); setDrawerTab("inspector"); setDrawerOpen(true); setArtifact(null); }
          },
          onHover: (info: PickingInfo<EntityItem>) => {
            setHoverInfo(info.object ? { x: info.x, y: info.y, text: `${info.object.name}\n${info.object.entity_type.toUpperCase()}` } : null);
          },
        })
      );
      if (viewState.zoom >= 6.2) {
        const lbls = visibleEntities.filter((e) => viewState.zoom >= 9.5 || MAJOR_NODE_NAMES.has(e.name));
        out.push(
          new TextLayer<EntityItem>({
            id: "osm-labels",
            data: lbls,
            getPosition: (d) => [d.lon, d.lat],
            getText: (d) => d.name.replace("Port of ", "").replace(" International Airport", " Intl"),
            getSize: 10.5,
            getColor: [216, 232, 248, 225],
            getBackgroundColor: [4, 10, 18, 175],
            background: true,
            backgroundPadding: [3, 1],
            getPixelOffset: [0, 18],
            fontFamily: "ui-monospace, monospace",
          })
        );
      }
    }

    if (visibleEvents.length > 0) {
      const tvMs = new Date(tV).getTime();
      const quakes = visibleEvents.filter((e) => e.source_id === "usgs_eq" || e.source_id === "ign_eq");
      const ageAlpha = (iso: string): number => {
        const dtMs = tvMs - new Date(iso).getTime();
        if (dtMs <= 86_400_000) return 235; // <24h crisp
        if (dtMs <= 7 * 86_400_000) return 155; // 1-7d medium
        return 75; // >7d subtle
      };
      if (quakes.length > 0) {
        out.push(
          new ScatterplotLayer<EventItem>({
            id: "quake-rings",
            data: quakes,
            opacity: dim(selection?.kind === "event"),
            getPosition: (d) => [d.lon as number, d.lat as number],
            getRadius: (d) => {
              const mag = Number((d.payload as Record<string, unknown>)?.mag ?? 2.0);
              return Math.max(2500, Math.pow(Math.max(1, mag), 2.15) * 1600);
            },
            radiusMinPixels: 6,
            radiusMaxPixels: 42,
            filled: true,
            stroked: true,
            getFillColor: (d) => [245, 158, 11, Math.round(ageAlpha(d.event_time) * 0.25)],
            getLineColor: (d) => [251, 146, 60, ageAlpha(d.event_time)],
            lineWidthMinPixels: 1.5,
            pickable: false,
          })
        );
      }
      out.push(
        new IconLayer<EventItem>({
          id: "events-icons",
          data: visibleEvents,
          opacity: dim(selection?.kind === "event"),
          getPosition: (d) => [d.lon as number, d.lat as number],
          getIcon: (d) => {
            if (d.source_id === "usgs_eq" || d.source_id === "ign_eq") return ICONS.earthquake;
            if (d.source_id === "nasa_firms") return ICONS.thermal;
            if (d.event_type === "cyber_outage" || d.event_type === "internet_outage") return ICONS.cyberAlert;
            return ICONS.news;
          },
          getColor: (d) => [255, 255, 255, ageAlpha(d.event_time)],
          getSize: (d) => (d.source_id === "usgs_eq" || d.source_id === "ign_eq" ? 28 : 24),
          sizeMinPixels: 18,
          sizeMaxPixels: 36,
          pickable: true,
          onClick: (info: PickingInfo<EventItem>) => {
            if (info.object) {
              setSelection({ kind: "event", data: info.object });
              setFocusedAlert(null);
              setDrawerTab("inspector");
              setDrawerOpen(true);
              setArtifact(null);
              if (info.object.lat !== null && info.object.lon !== null) {
                setViewState((v) => ({ ...v, latitude: info.object!.lat as number, longitude: info.object!.lon as number, zoom: Math.max(v.zoom, 7.5) }));
              }
            }
          },
          onHover: (info: PickingInfo<EventItem>) => {
            setHoverInfo(info.object ? { x: info.x, y: info.y, text: `${info.object.source_id.toUpperCase()} [${info.object.geo_precision}]\n${info.object.summary ?? info.object.logical_key}` } : null);
          },
        })
      );
    }

    if (visibleTracks.length > 0) {
      if (layers.trails) {
        const trails = visibleTracks.filter((tr) => tr.trail.length >= 2);
        if (trails.length > 0) {
          out.push(
            new PathLayer<TrackItem>({
              id: "track-trails",
              data: trails,
              getPath: (d) => d.trail,
              getColor: (d) => (d.kind === "aircraft" ? [16, 185, 129, 210] : [56, 189, 248, 210]),
              widthMinPixels: 2,
            })
          );
        }
      }
      out.push(
        new IconLayer<TrackItem>({
          id: "track-icons",
          data: visibleTracks,
          opacity: dim(selection?.kind === "track"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => {
            if (d.kind === "vessel") return ICONS.vessel;
            return d.squawk && EMERGENCY_SQUAWKS.has(d.squawk) ? ICONS.aircraftAlert : ICONS.aircraftNormal;
          },
          getAngle: (d) => -d.heading_deg,
          getSize: (d) => (d.kind === "vessel" ? 18 : 26),
          sizeMinPixels: 13,
          sizeMaxPixels: 30,
          pickable: true,
          onClick: (info: PickingInfo<TrackItem>) => {
            if (info.object) { setSelection({ kind: "track", data: info.object }); setDrawerTab("inspector"); setDrawerOpen(true); setArtifact(null); }
          },
          onHover: (info: PickingInfo<TrackItem>) => {
            if (!info.object) { setHoverInfo(null); return; }
            const t = info.object;
            const spd = t.kind === "aircraft" ? `${Math.round(t.velocity * 1.94384)} kt` : `${t.velocity.toFixed(1)} kn`;
            setHoverInfo({ x: info.x, y: info.y, text: `${t.label} (${t.track_id})\n${t.kind === "aircraft" ? formatFlightLevel(t.altitude_m) : "AIS"} · ${spd} · hdg ${Math.round(t.heading_deg)}°` });
          },
        })
      );
    }

    if (layers.adsbMil && extraLayers && extraLayers.adsb_aircraft.length > 0) {
      out.push(
        new ScatterplotLayer({
          id: "adsb-mil-layer",
          data: extraLayers.adsb_aircraft,
          opacity: focusedAlert?.alert_type === "ew_jamming_candidate" ? 1.0 : dim(false),
          getPosition: (d) => [d.lon, d.lat],
          getFillColor: (d) =>
            d.squawk && EMERGENCY_SQUAWKS.has(d.squawk)
              ? [239, 68, 68, 255]
              : d.is_military
              ? [251, 146, 60, 235]
              : [52, 211, 153, 210],
          getRadius: (d) => (d.is_military ? 6500 : 4500),
          radiusMinPixels: 4,
          radiusMaxPixels: 9,
          stroked: true,
          getLineColor: [15, 23, 42, 220],
          lineWidthMinPixels: 1,
          pickable: true,
          onHover: (info) => {
            if (!info.object) { setHoverInfo(null); return; }
            const a = info.object;
            setHoverInfo({
              x: info.x,
              y: info.y,
              text: `${a.is_military ? "[MIL] " : ""}${a.callsign ?? a.icao24} (${a.aircraft_type ?? "?"})\nReg ${a.registration ?? "?"} · ${a.alt_baro_ft ?? "?"}ft · NACp ${a.nac_p ?? "?"}`,
            });
          },
        })
      );
    }

    if (layers.gpsjam && extraLayers && extraLayers.gpsjam_cells.length > 0) {
      out.push(
        new H3HexagonLayer({
          id: "gpsjam-h3-layer",
          data: extraLayers.gpsjam_cells,
          opacity: focusedAlert?.alert_type === "ew_jamming_candidate" ? 1.0 : dim(false),
          getHexagon: (d) => d.h3_hex,
          extruded: false,
          filled: true,
          stroked: true,
          getFillColor: (d) => [
            239,
            Math.max(45, Math.round(190 - d.score * 175)),
            35,
            Math.min(205, Math.round(85 + d.score * 130)),
          ],
          getLineColor: [251, 191, 36, 185],
          lineWidthMinPixels: 1,
          pickable: true,
          onHover: (info) => {
            if (!info.object) { setHoverInfo(null); return; }
            const g = info.object;
            setHoverInfo({
              x: info.x,
              y: info.y,
              text: `GPSJam ${g.h3_hex}\nInterference ${(g.score * 100).toFixed(1)}% (bad=${g.bad}/good=${g.good})\n${g.event_time.slice(0, 10)} daily agg`,
            });
          },
        })
      );
    }

    if (focusedAlert && focusedAlert.lat !== null && focusedAlert.lon !== null) {
      out.push(
        new ScatterplotLayer<FusionAlert>({
          id: "focused-alert-beacon",
          data: [focusedAlert],
          getPosition: (d) => [d.lon as number, d.lat as number],
          getRadius: 45_000,
          radiusMinPixels: 18,
          radiusMaxPixels: 60,
          filled: true,
          stroked: true,
          getFillColor: [244, 63, 94, 55],
          getLineColor: [251, 113, 133, 255],
          lineWidthMinPixels: 2.5,
        })
      );
    }

    return out;
  }, [basemap, showLabelsOverlay, s2Enabled, s2Scene, s2Opacity, tV, effectiveTk, filteredVectorFeatures, layers, aoiBoxFeature, h3Counts, coarseEvents, weather, orbits, sarDetections, snapshot, visibleEntities, visibleEvents, visibleTracks, extraLayers, hoveredGeomId, selection, focusedAlert, viewState.zoom]);

  const counts = snapshot?.meta.counts ?? {};
  const openskyCnt = snapshot?.tracks.filter((t) => t.kind === "aircraft").length ?? 0;
  const aisCnt = snapshot?.tracks.filter((t) => t.kind === "vessel").length ?? 0;
  const quakeCnt = snapshot?.events.filter((e) => e.source_id === "usgs_eq" || e.source_id === "ign_eq").length ?? 0;
  const gdeltCnt = snapshot?.events.filter((e) => e.source_id === "gdelt_events").length ?? 0;
  const powerCnt = snapshot?.entities.filter((e) => e.entity_type === "power_plant" || e.entity_type === "substation").length ?? 0;
  const coreInfraCnt = (counts.entities ?? 0) - powerCnt;

  return (
    <div className="app-shell">
      <div className="globe-container">
        <DeckGL
          views={globeView}
          viewState={viewState}
          onViewStateChange={({ viewState: next }: { viewState: unknown }) => setViewState(next as typeof GIBRALTAR_VIEW)}
          controller={true}
          layers={deckLayers}
          onClick={(info) => {
            if (!info.object && info.coordinate && info.coordinate.length >= 2) {
              void loadAreaDossier(info.coordinate[1], info.coordinate[0]);
            }
          }}
        />
      </div>

      {/* Top HUD */}
      <div className="hud-top">
        <div className="hud-pill">
          <span className="dot-live" />
          <strong>NETON</strong>
          <span>{selectedAoi}</span>
        </div>
        <div className="hud-pill" style={{ gap: 3, flexWrap: "wrap" }}>
          {CAMERA_PRESETS.map((p) => (
            <button
              key={p.id}
              className={`btn btn-compact ${p.id === selectedAoi ? "btn-active" : ""}`}
              onClick={() => { setSelectedAoi(p.aoi); setViewState(p.view); }}
            >
              {p.label}
            </button>
          ))}
        </div>
        <div className="hud-pill">
          <span>AIR {openskyCnt}</span>
          <span>MIL {extraLayers?.adsb_aircraft.filter((a) => a.is_military).length ?? 0}</span>
          <span>SEA {aisCnt}</span>
          <span>SAT {orbits.length}</span>
          <span>KP {extraLayers?.space_weather ? extraLayers.space_weather.kp_index.toFixed(1) : "—"}</span>
          <span>{snapshot ? `${snapshot.meta.query_ms}ms` : "..."}</span>
        </div>
        <button className="hud-pill btn btn-compact" onClick={() => { setDrawerOpen(true); setDrawerTab("alerts"); }}>
          Alerts ({alerts.length})
        </button>
        <button className="hud-pill btn btn-compact" onClick={() => { setDrawerOpen(true); setDrawerTab("sources"); }}>
          Sources ({sources.length})
        </button>
        {(selection || focusedAlert) && (
          <button
            className="hud-pill btn btn-active btn-compact"
            onClick={() => { setSelection(null); setFocusedAlert(null); }}
          >
            Clear Focus ✕
          </button>
        )}
        {apiError && <div className="hud-pill error-banner">{apiError}</div>}
      </div>

      {/* Camera controls */}
      <div className="camera-controls">
        <button className="cam-btn" onClick={() => setViewState((v) => ({ ...v, zoom: Math.min(v.maxZoom, v.zoom + 0.8) }))}>+</button>
        <button className="cam-btn" onClick={() => setViewState((v) => ({ ...v, zoom: Math.max(v.minZoom, v.zoom - 0.8) }))}>−</button>
        <button className="cam-btn" onClick={() => setViewState(selectedAoi === "baltic_ais" ? BALTIC_VIEW : GIBRALTAR_VIEW)}>⌖</button>
      </div>

      {/* Left Grouped Layer Rail */}
      <aside className={`left-rail ${railCollapsed ? "collapsed" : ""}`}>
        <div className="rail-header">
          <span className="section-title" style={{ margin: 0 }}>{railCollapsed ? "Layers" : "Multi-Domain Layers"}</span>
          <button className="btn btn-compact" onClick={() => setRailCollapsed((c) => !c)}>{railCollapsed ? "▸" : "◂"}</button>
        </div>
        {!railCollapsed && (
          <>
            <div className="segmented">
              {(["satellite", "dark", "offline"] as const).map((m) => (
                <button key={m} className={`seg-btn ${basemap === m ? "active" : ""}`} onClick={() => setBasemap(m)}>
                  {m === "satellite" ? "Sat" : m === "dark" ? "Dark" : "Offline"}
                </button>
              ))}
            </div>
            {basemap !== "offline" && (
              <label className="layer-row" style={{ fontSize: 11 }}>
                <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                  <input type="checkbox" checked={showLabelsOverlay} onChange={(e) => setShowLabelsOverlay(e.target.checked)} />
                  Labels Overlay
                </span>
              </label>
            )}

            <div className="imagery-card">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <span className="section-title" style={{ margin: 0 }}>Sentinel-2 L2A</span>
                {s2Scene && <input type="checkbox" checked={s2Enabled} onChange={(e) => setS2Enabled(e.target.checked)} />}
              </div>
              {s2Scene ? (
                <>
                  <div style={{ fontFamily: "var(--mono)", fontSize: 10, color: "var(--muted)" }}>
                    {s2Scene.platform.toUpperCase()} · {s2Scene.acquisition_time.slice(0, 10)} · {s2Scene.cloud_cover_pct?.toFixed(1) ?? "?"}% cloud
                  </div>
                  <input type="range" min={0} max={100} value={Math.round(s2Opacity * 100)} onChange={(e) => setS2Opacity(Number(e.target.value) / 100)} />
                </>
              ) : (
                <div style={{ fontSize: 10, color: "var(--muted)" }}>Run <code>make ingest-sentinel2</code></div>
              )}
            </div>

            <div className="section-title" style={{ marginBottom: 2 }}>Live Moving</div>
            {([
              ["opensky", "OpenSky ADS-B", ICONS.aircraftNormal.url, String(openskyCnt)],
              ["adsbMil", "adsb.lol Military", ICONS.aircraftAlert.url, String(extraLayers?.adsb_aircraft.filter((a) => a.is_military).length ?? 0)],
              [
                "gpsjam",
                "GPSJam (H3 r4)",
                null,
                extraLayers && extraLayers.gpsjam_cells.length > 0
                  ? `${extraLayers.gpsjam_cells.length} cells`
                  : "0 in view",
              ],
              ["ais", "Digitraffic Live AIS", ICONS.vessel.url, String(aisCnt)],
              ["orbits", "Satellite Orbits (sgp4)", ICONS.satellite.url, String(orbits.length)],
              ["trails", "Track Trails", null, String(visibleTracks.filter((t) => t.trail.length >= 2).length)],
            ] as const).map(([k, lbl, ic, c]) => (
              <div key={k} className="layer-row" onClick={() => toggle(k)}>
                <label onClick={(e) => e.stopPropagation()}><input type="checkbox" checked={layers[k]} onChange={() => toggle(k)} />{ic ? <img src={ic} alt="" className="layer-icon" /> : <span className="legend-line" style={{ width: 12, background: k === "gpsjam" ? "#f59e0b" : "#10b981" }} />}<span>{lbl}</span></label>
                <span className="count-pill">{c}</span>
              </div>
            ))}

            <div className="section-title" style={{ marginTop: 6, marginBottom: 2 }}>Events &amp; SAR</div>
            {([
              ["quakes", "USGS + IGN Quakes", ICONS.earthquake.url, quakeCnt],
              ["gdelt", "GDELT Incidents", ICONS.news.url, gdeltCnt],
              ["sar", "S-1 CFAR (Preview)", ICONS.sarTarget.url, sarDetections.length],
              ["cyber", "Cyber / IODA Outages", ICONS.cyberAlert.url, intelFeed?.advisories.length ?? 0],
              ["firms", "FIRMS Thermal", ICONS.thermal.url, snapshot?.events.filter((e) => e.source_id === "nasa_firms").length ?? 0],
              ["weather", "Open-Meteo Wind/Wave", ICONS.windArrow.url, weather.length],
              ["uncertaintyRings", "Coarse Geo Rings", null, coarseEvents.length],
            ] as const).map(([k, lbl, ic, c]) => (
              <div key={k} className="layer-row" onClick={() => toggle(k)}>
                <label onClick={(e) => e.stopPropagation()}><input type="checkbox" checked={layers[k]} onChange={() => toggle(k)} />{ic ? <img src={ic} alt="" className="layer-icon" /> : <span className="legend-line" style={{ width: 12, background: "#f59e0b" }} />}<span>{lbl}</span></label>
                <span className="count-pill">{c}</span>
              </div>
            ))}

            <div className="section-title" style={{ marginTop: 6, marginBottom: 2 }}>Networks &amp; Infra</div>
            {([
              ["infraCore", "Ports/Air/Refinery", ICONS.port.url, coreInfraCnt],
              ["powerPoints", "Power / Substations", ICONS.power_plant.url, powerCnt],
              ["cables", "Submarine Cables", null, vectorCounts.submarine_cable ?? 0],
              ["pipelines", "Pipelines", null, vectorCounts.pipeline ?? 0],
              ["zones", "Anchorages / Restricted Zones", null, (vectorCounts.anchorage ?? 0) + (vectorCounts.military_zone ?? 0)],
              ["powerLines", "Power Lines", null, vectorCounts.power_line ?? 0],
              ["transport", "Rail & Highways", null, (vectorCounts.rail ?? 0) + (vectorCounts.highway ?? 0)],
              ["infraArcs", "Infra Exposure Arcs", null, counts.event_entity_links ?? 0],
              ["eventArcs", "Cluster/Cooc Arcs", null, counts.event_links ?? 0],
              ["h3Hex", "H3 r5 Density", null, h3Counts.length],
              ["aoiBox", "AOI Boundary", null, 1],
            ] as const).map(([k, lbl, ic, c]) => (
              <div key={k} className="layer-row" onClick={() => toggle(k)}>
                <label onClick={(e) => e.stopPropagation()}><input type="checkbox" checked={layers[k]} onChange={() => toggle(k)} />{ic ? <img src={ic} alt="" className="layer-icon" /> : <span className="legend-line" style={{ width: 12, background: k === "cables" ? "#22d3ee" : k === "pipelines" ? "#f59e0b" : k === "infraArcs" ? "#f43f5e" : "#38bdf8" }} />}<span>{lbl}</span></label>
                <span className="count-pill">{c}</span>
              </div>
            ))}

            <div className="section-title" style={{ marginTop: 6, marginBottom: 2 }}>Bookmarks</div>
            <div className="bookmark-list">
              {(health?.timeline_bookmarks ?? []).map((bm) => (
                <button key={bm.id} className="btn btn-compact" onClick={() => jumpToBookmark(bm)}>{bm.label}</button>
              ))}
            </div>

            <div className="status-note">
              <div>Live AIS: Digitraffic Finland (aisstream.io deprecated 2026-12-31)</div>
              <div>Click empty map for Area Dossier (25 km)</div>
            </div>
          </>
        )}
      </aside>

      {/* Right Drawer: Inspector | Area Dossier | Global Feed */}
      {drawerOpen && (
        <aside className="right-drawer">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <div className="drawer-tabs" style={{ flex: 1, marginRight: 6 }}>
              <button className={`seg-btn ${drawerTab === "inspector" ? "active" : ""}`} onClick={() => setDrawerTab("inspector")}>Insp</button>
              <button className={`seg-btn ${drawerTab === "dossier" ? "active" : ""}`} onClick={() => setDrawerTab("dossier")}>Area</button>
              <button className={`seg-btn ${drawerTab === "alerts" ? "active" : ""}`} onClick={() => setDrawerTab("alerts")}>Alerts</button>
              <button className={`seg-btn ${drawerTab === "feed" ? "active" : ""}`} onClick={() => setDrawerTab("feed")}>Feed</button>
              <button className={`seg-btn ${drawerTab === "sources" ? "active" : ""}`} onClick={() => setDrawerTab("sources")}>Src</button>
            </div>
            <button className="btn btn-compact" onClick={() => setDrawerOpen(false)}>✕</button>
          </div>

          {drawerTab === "inspector" && selection && (
            <div className="card">
              <div className="section-title">{selection.kind}</div>
              <pre className="raw-pre" style={{ maxHeight: 220 }}>{JSON.stringify(selection.data, null, 2)}</pre>
              {"artifact_id" in selection.data && selection.data.artifact_id && (
                <button className="btn btn-active" style={{ marginTop: 6, width: "100%" }} onClick={() => void inspectArtifact(selection.data.artifact_id as string, selection.kind === "event" ? selection.data : undefined)}>
                  Load Raw Bronze Provenance
                </button>
              )}
              {artifactError && <div className="error-banner">{artifactError}</div>}
              {artifact && (
                <div style={{ marginTop: 8 }}>
                  <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 4 }}>
                    <span style={{ fontSize: 10, color: "var(--muted)" }}>{artifact.artifact_id.slice(0, 12)} ({artifact.raw_size_bytes} B)</span>
                    <button className="btn btn-compact" onClick={() => { void navigator.clipboard?.writeText(artifact.artifact_id); setCopiedSha(true); }}>{copiedSha ? "Copied" : "Copy SHA"}</button>
                  </div>
                  <pre className="raw-pre">{artifact.snippet}</pre>
                </div>
              )}
            </div>
          )}

          {drawerTab === "dossier" && (
            dossier ? (
              <>
                <div className="card">
                  <div className="section-title">Area Dossier ({dossier.query.lat.toFixed(3)}, {dossier.query.lon.toFixed(3)} · {dossier.query.radius_km} km)</div>
                  {dossier.weather && (
                    <div style={{ fontFamily: "var(--mono)", fontSize: 10.5, color: "#67e8f9" }}>
                      Wind {dossier.weather.wind_speed_10m_ms?.toFixed(1) ?? "?"} m/s · Wave {dossier.weather.wave_height_m?.toFixed(2) ?? "—"} m · SST {dossier.weather.sea_surface_temp_c?.toFixed(1) ?? "—"} °C
                    </div>
                  )}
                </div>
                <div className="card"><div className="section-title">Infra ({dossier.entities.length})</div>{dossier.entities.slice(0, 8).map((e) => <div key={e.entity_id} className="rel-item"><span>{e.name} ({e.entity_type})</span><span>{e.distance_km} km</span></div>)}</div>
                <div className="card"><div className="section-title">Tracks ({dossier.tracks.length})</div>{dossier.tracks.slice(0, 8).map((t) => <div key={`${t.dataset}-${t.track_id}`} className="rel-item"><span>{t.label}</span><span>{t.distance_km} km</span></div>)}</div>
                <div className="card"><div className="section-title">Events ({dossier.events.length})</div>{dossier.events.slice(0, 6).map((e) => <div key={e.event_id} className="rel-item"><span>{e.summary ?? e.logical_key}</span><span>{e.distance_km} km</span></div>)}</div>
                <div className="card"><div className="section-title">Overhead Sats ({dossier.overhead_satellites.length})</div>{dossier.overhead_satellites.map((s) => <div key={s.name} className="rel-item"><span>{s.name} ({s.alt_km} km)</span><span>{s.distance_km} km</span></div>)}</div>
              </>
            ) : <div className="card">Click anywhere on the globe to generate a 25 km Area Dossier.</div>
          )}

          {drawerTab === "alerts" && (
            <div className="card">
              <div className="section-title">Cross-Domain Fusion Alerts ({alerts.length})</div>
              {alerts.length === 0 ? (
                <div style={{ fontSize: 11, color: "var(--muted)" }}>No alerts generated yet. Run <code>make fusion-once</code>.</div>
              ) : (
                alerts.slice(0, 30).map((al) => (
                  <div
                    key={al.id}
                    className="rel-item"
                    style={{ flexDirection: "column", alignItems: "flex-start", gap: 2, borderColor: focusedAlert?.id === al.id ? "var(--accent)" : undefined }}
                    onClick={() => {
                      setFocusedAlert(al);
                      setSelection(null);
                      if (al.lat !== null && al.lon !== null) {
                        setViewState((v) => ({ ...v, latitude: al.lat as number, longitude: al.lon as number, zoom: Math.max(v.zoom, 5.5) }));
                      }
                    }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", width: "100%" }}>
                      <strong style={{ fontSize: 11 }}>{al.title}</strong>
                      <span className="count-pill">{Math.round(al.score)}</span>
                    </div>
                    <div style={{ fontSize: 10, color: "var(--muted)" }}>{al.alert_type} · {al.severity}</div>
                    {al.suppressed_reason && (
                      <div style={{ fontSize: 9.5, color: "#fbbf24" }}>SUPPRESSED: {al.suppressed_reason}</div>
                    )}
                    {al.summary && <div style={{ fontSize: 10, color: "#cbd5e1" }}>{al.summary}</div>}
                  </div>
                ))
              )}
            </div>
          )}

          {drawerTab === "sources" && (
            <div className="card">
              <div className="section-title">53-Source Registry &amp; Licenses ({sources.length})</div>
              {sources.map((s) => (
                <div key={s.source_id} className="rel-item" style={{ flexDirection: "column", alignItems: "flex-start", gap: 2 }}>
                  <div style={{ display: "flex", justifyContent: "space-between", width: "100%" }}>
                    <strong style={{ fontSize: 10.5 }}>{s.source_id}</strong>
                    <span style={{ fontSize: 9.5, color: s.last_run?.status === "ok" ? "var(--emerald)" : s.operational_status === "sunset" ? "var(--danger)" : "#fbbf24" }}>
                      {s.last_run?.status ?? s.operational_status}
                    </span>
                  </div>
                  <div style={{ fontSize: 9.5, color: "var(--muted)" }}>
                    {s.domain} · {s.license_spdx} {s.non_commercial_only ? "· NC" : ""} · lag {s.expected_lag_sec}s
                  </div>
                  {s.missing_env_vars.length > 0 && (
                    <div style={{ fontSize: 9.5, color: "#f87171" }}>Missing env: {s.missing_env_vars.join(", ")}</div>
                  )}
                </div>
              ))}
            </div>
          )}

          {drawerTab === "feed" && (
            <>
              {extraLayers && extraLayers.feed_items.length > 0 && (
                <div className="card">
                  <div className="section-title">Global Intel Feed ({extraLayers.feed_items.length})</div>
                  {extraLayers.feed_items.slice(0, 25).map((fi) => (
                    <div key={fi.logical_key} className="rel-item" style={{ flexDirection: "column", alignItems: "flex-start" }}>
                      <strong style={{ fontSize: 10.5 }}>[{fi.source_id}] {fi.title}</strong>
                      <span style={{ fontSize: 9.5, color: "var(--muted)" }}>{fi.domain} · {fi.severity} · {fi.source_event_time.slice(0, 16)}</span>
                    </div>
                  ))}
                </div>
              )}
              {intelFeed && (
                <div className="card">
                  <div className="section-title">CISA KEV Advisories ({intelFeed.advisories.length})</div>
                  {intelFeed.advisories.slice(0, 12).map((a) => (
                    <div key={a.advisory_id} className="rel-item" style={{ flexDirection: "column", alignItems: "flex-start" }}>
                      <strong>{a.advisory_id} · {a.vendor ?? ""}</strong>
                      <span style={{ color: "var(--muted)" }}>{a.title.slice(0, 72)}</span>
                    </div>
                  ))}
                </div>
              )}
            </>
          )}
        </aside>
      )}

      {/* Bottom Legend + Attribution */}
      <div className="legend-box">
        <span className="legend-item"><img src={ICONS.aircraftNormal.url} alt="" className="legend-icon" />Civil Air</span>
        <span className="legend-item"><span className="legend-swatch" style={{ background: "#fb923c" }} />Mil Air</span>
        <span className="legend-item"><img src={ICONS.vessel.url} alt="" className="legend-icon" />Vessel</span>
        <span className="legend-item"><img src={ICONS.satellite.url} alt="" className="legend-icon" />Orbit</span>
        <span className="legend-item"><img src={ICONS.sarTarget.url} alt="" className="legend-icon" />SAR (Preview)</span>
        <span className="legend-item"><img src={ICONS.earthquake.url} alt="" className="legend-icon" />Quake</span>
        <span className="legend-item"><span className="legend-swatch" style={{ background: "#ef4444" }} />GPSJam</span>
        <span className="legend-item"><img src={ICONS.cyberAlert.url} alt="" className="legend-icon" />Cyber/IODA</span>
        <span className="legend-item"><img src={ICONS.windArrow.url} alt="" className="legend-icon" />Wind</span>
        <span className="legend-item"><span className="legend-line" style={{ background: "rgba(34, 211, 238, 0.55)" }} />Cable</span>
        <span className="legend-item"><span className="legend-line" style={{ background: "rgba(245, 158, 11, 0.75)" }} />Pipeline</span>
      </div>
      <div className="attribution">
        {basemap === "satellite" ? "© Esri World Imagery" : basemap === "dark" ? "© CARTO/OSM" : "© Natural Earth"} · © Copernicus S-1/S-2 · © Digitraffic · © Open-Meteo · © CelesTrak
      </div>

      {/* Bottom Dual-Time Scrubber */}
      <footer className="bottom-bar">
        <div className="time-row">
          <div className="time-group">
            <span>T_v</span>
            <input className="time-input" value={tV} onChange={(e) => { setTV(e.target.value); if (lockTk) setTK(e.target.value); }} size={21} />
            <button className="btn btn-compact" onClick={() => setTV((p) => stepIso(p, -15))}>-15m</button>
            <button className="btn btn-compact" onClick={() => setTV((p) => stepIso(p, 15))}>+15m</button>
          </div>
          <div className="time-group">
            <span>T_k</span>
            <input className="time-input" value={lockTk ? tV : tK} disabled={lockTk} onChange={(e) => setTK(e.target.value)} size={21} />
            <label style={{ display: "flex", alignItems: "center", gap: 4 }}>
              <input type="checkbox" checked={lockTk} onChange={(e) => { setLockTk(e.target.checked); if (e.target.checked) setTK(tV); }} />
              Lock
            </label>
          </div>
          <button className="btn btn-active btn-compact" onClick={() => setPlaying((p) => !p)}>{playing ? "Pause" : "Play"}</button>
          <button
            className="btn btn-active btn-compact"
            onClick={() => {
              const n = new Date().toISOString().slice(0, 19) + "Z";
              setPlaying(false);
              setLockTk(false);
              setTV(n);
              setTK(n);
            }}
          >
            Sync Live
          </button>
        </div>
        <div className="time-row">
          <div className="time-group">
            <span>Tracks</span>
            <select className="select-input" value={trackWindowMin} onChange={(e) => setTrackWindowMin(Number(e.target.value))}>
              <option value={5}>5m</option><option value={30}>30m</option><option value={60}>1h</option><option value={120}>2h</option><option value={1440}>24h</option>
            </select>
          </div>
          <div className="time-group">
            <span>Events</span>
            <select className="select-input" value={eventWindowMode} onChange={(e) => setEventWindowMode(e.target.value as "all" | "1" | "7" | "30")}>
              <option value="all">All ≤ T_v</option><option value="1">24h</option><option value="7">7d</option><option value="30">30d</option>
            </select>
          </div>
          <div className="time-group" style={{ marginLeft: "auto", color: "var(--muted)" }}>
            <span>Coarse rings: {coarseEvents.length}</span> · <span>Zoom: {viewState.zoom.toFixed(1)}</span>
          </div>
        </div>
      </footer>

      {hoverInfo && <div className="tooltip-box" style={{ left: hoverInfo.x + 14, top: hoverInfo.y + 14 }}>{hoverInfo.text}</div>}
    </div>
  );
}
