import { useEffect, useMemo, useState } from "react";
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
import { ChevronDown, Crosshair, Minus, Plus } from "lucide-react";
import {
  getEntityIcon,
  getEventIcon,
  getSatelliteIcon,
  ICONS,
  isTankerOrIsr,
} from "../../lib/icons";
import {
  deadReckon,
  formatAgeLabel,
  KTS_TO_MS,
  MAX_AIR_EXTRAP_SEC,
  MAX_SEA_EXTRAP_SEC,
  propagateSatellitesSgp4,
  type DeadReckonResult,
} from "../../lib/motion";
import {
  CAMERA_PRESETS,
  EMERGENCY_SQUAWKS,
  formatFlightLevel,
  haversineKm,
  MAJOR_NODE_NAMES,
} from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";
import type {
  AdsbAircraft,
  EntityItem,
  EventItem,
  FusionAlert,
  GpsJamCell,
  HotspotItem,
  OrbitSat,
  SarDetection,
  TrackItem,
  WeatherPoint,
} from "../../types/api";

const COUNTRIES_GEOJSON = feature(
  worldAtlas as unknown as Topology<{ countries: GeometryCollection }>,
  (worldAtlas as unknown as Topology<{ countries: GeometryCollection }>).objects.countries
) as unknown as FeatureCollection;

const ESRI_IMAGERY_URL =
  "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}";
const ESRI_LABELS_URL =
  "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}";
const ESRI_DARK_GRAY_URL =
  "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}";
const ESRI_DARK_GRAY_REF_URL =
  "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}";

// Strict 3-Tone Palette RGB
// Bone / Cool Steel (#E6EAF0 / #7C8798): UI, normal tracks, gridlines, supporting arcs
// Muted Crimson (#C93B43):               CRITICAL / OFAC / L4_CONFIRMED / primary critical arc
// Desaturated Amber (#C78A2E):           L2_ELEVATED / L3_HIGH / GPSJam / MIL watch states
const CLR_OCEAN: [number, number, number] = [9, 12, 16];
const CLR_LAND: [number, number, number] = [22, 27, 36];
const CLR_COAST: [number, number, number] = [47, 57, 71];
const CLR_CRIMSON: [number, number, number] = [209, 61, 69];
const CLR_AMBER: [number, number, number] = [199, 138, 46];
const CLR_STEEL: [number, number, number] = [122, 132, 148];
const CLR_BONE: [number, number, number] = [230, 234, 240];

/** Split a polyline into crisp alternating dashed segments (WebGL-safe, zero extension deps). */
function toDashedSegments(pts: [number, number][], dashPts = 2, gapPts = 1): [number, number][][] {
  const out: [number, number][][] = [];
  const step = Math.max(2, dashPts + gapPts);
  for (let i = 0; i + 1 < pts.length; i += step) {
    const end = Math.min(pts.length, i + dashPts);
    if (end - i >= 2) out.push(pts.slice(i, end));
  }
  return out;
}

function buildPolarCap(latStart: number, latPole: number, segments = 180): Feature {
  const ring: [number, number][] = [];
  for (let i = 0; i <= segments; i++) {
    ring.push([-180 + (360 * i) / segments, latStart]);
  }
  for (let i = segments; i >= 0; i--) {
    ring.push([-180 + (360 * i) / segments, latPole]);
  }
  return {
    type: "Feature",
    properties: {},
    geometry: { type: "Polygon", coordinates: [ring] },
  };
}

function buildParallelRing(lat: number, segments = 180): [number, number][] {
  const pts: [number, number][] = [];
  for (let i = 0; i <= segments; i++) {
    pts.push([-180 + (360 * i) / segments, lat]);
  }
  return pts;
}

function buildMeridianLine(lon: number, segments = 90): [number, number][] {
  const pts: [number, number][] = [];
  for (let i = 0; i <= segments; i++) {
    pts.push([lon, -82 + (164 * i) / segments]);
  }
  return pts;
}

const OCEAN_SPHERE: Feature = {
  type: "Feature",
  properties: {},
  geometry: {
    type: "Polygon",
    coordinates: [
      [
        ...buildParallelRing(-89.9, 120),
        ...buildParallelRing(89.9, 120).reverse(),
        [-180, -89.9],
      ],
    ],
  },
};

const NORTH_POLAR_CAP = buildPolarCap(84.2, 89.95, 180);
const SOUTH_POLAR_CAP = buildPolarCap(-89.95, -84.2, 180);

// Fine 15° parallel / 30° meridian cartographic graticule
const GRATICULE_PATHS: { path: [number, number][]; major?: boolean }[] = [
  ...[-75, -60, -45, -30, -15, 0, 15, 30, 45, 60, 75].map((lat) => ({
    path: buildParallelRing(lat, 180),
    major: lat === 0,
  })),
  ...Array.from({ length: 12 }, (_, idx) => -180 + idx * 30).map((lon) => ({
    path: buildMeridianLine(lon, 72),
    major: lon === 0,
  })),
];

function shortSatLabel(name: string): string {
  const up = name.toUpperCase();
  if (up.includes("ISS")) return "ISS";
  const m = /SENTINEL[- ]?([0-9]+[A-Z]?)/.exec(up);
  if (m) return `S-${m[1]}`;
  return name.slice(0, 8);
}

function shortNodeLabel(raw: string): string {
  const clean = raw
    .replace(/^Sanctioned vessel match:\s*/i, "OFAC ")
    .replace(/^GNSS interference\s*/i, "GPSJam ")
    .replace(/^Port of\s+/i, "")
    .replace(/\s+International Airport$/i, " Intl")
    .replace(/\s+Air Force Base$/i, " AFB")
    .trim();
  return clean.length > 34 ? `${clean.slice(0, 33)}…` : clean;
}

const GROUND_OVERLAY_PARAMS = {
  depthWriteEnabled: false,
  depthCompare: "always" as const,
};

function isFeaturedCubaCable(geomId: string, name: string): boolean {
  const s = `${geomId} ${name}`.toLowerCase();
  return s.includes("alba-1") || s.includes("arimao");
}

function isCriticalLevel(level: string | undefined | null): boolean {
  const up = (level ?? "").toUpperCase();
  return up === "CRITICAL" || up === "L4_CONFIRMED";
}

function isWatchLevel(level: string | undefined | null): boolean {
  const up = (level ?? "").toUpperCase();
  return (
    up === "HIGH" ||
    up === "MEDIUM" ||
    up.startsWith("L2") ||
    up.startsWith("L3") ||
    up === "L4_UNCORROBORATED" ||
    up.includes("EW")
  );
}

function featureMidpoint(f: Feature): [number, number] | null {
  const g = f.geometry;
  if (!g) return null;
  if (g.type === "Point") return [g.coordinates[0], g.coordinates[1]];
  if (g.type === "LineString" && g.coordinates.length > 0) {
    const mid = g.coordinates[Math.floor(g.coordinates.length / 2)];
    return [mid[0], mid[1]];
  }
  if (g.type === "MultiLineString" && g.coordinates.length > 0) {
    const line = g.coordinates[0];
    if (line.length > 0) {
      const mid = line[Math.floor(line.length / 2)];
      return [mid[0], mid[1]];
    }
  }
  return null;
}

interface UnifiedMapEdge {
  id: string;
  srcKey: string;
  dstKey: string;
  srcPos: [number, number];
  dstPos: [number, number];
  srcLabel: string;
  dstLabel: string;
  relation: string;
  tier: "critical" | "watch" | "default";
  score: number;
  origin: "graph" | "conclusion" | "snapshot";
}

interface FocusNodeBadge {
  key: string;
  label: string;
  pos: [number, number];
  tier: "critical" | "watch" | "default";
}

interface GlobeViewportProps {
  onEmptyClick: (lat: number, lon: number) => void;
  onFocusAlert: (al: FusionAlert) => void;
}

export function GlobeViewport({ onEmptyClick, onFocusAlert }: GlobeViewportProps) {
  const [hoveredGeomId, setHoveredGeomId] = useState<string | null>(null);
  const [hoveredFocusKey, setHoveredFocusKey] = useState<string | null>(null);
  const [hoveredEdgeChain, setHoveredEdgeChain] = useState<string | null>(null);
  const [nowTickMs, setNowTickMs] = useState(() => Date.now());

  const basemap = useTerminalStore((s) => s.basemap);
  const showLabelsOverlay = useTerminalStore((s) => s.showLabelsOverlay);
  const s2Enabled = useTerminalStore((s) => s.s2Enabled);
  const s2Scene = useTerminalStore((s) => s.s2Scene);
  const s2Opacity = useTerminalStore((s) => s.s2Opacity);
  const layers = useTerminalStore((s) => s.layers);
  const selectedAoi = useTerminalStore((s) => s.selectedAoi);
  const activePresetId = useTerminalStore((s) => s.activePresetId);
  const globalScope = useTerminalStore((s) => s.globalScope);
  const aois = useTerminalStore((s) => s.aois);
  const viewState = useTerminalStore((s) => s.viewState);
  const setSelectedAoi = useTerminalStore((s) => s.setSelectedAoi);
  const setGlobalScope = useTerminalStore((s) => s.setGlobalScope);
  const setViewState = useTerminalStore((s) => s.setViewState);
  const setActivePresetId = useTerminalStore((s) => s.setActivePresetId);
  const resetCamera = useTerminalStore((s) => s.resetCamera);
  const layerDockOpen = useTerminalStore((s) => s.layerDockOpen);

  const snapshot = useTerminalStore((s) => s.snapshot);
  const vectors = useTerminalStore((s) => s.vectors);
  const orbits = useTerminalStore((s) => s.orbits);
  const weather = useTerminalStore((s) => s.weather);
  const sarDetections = useTerminalStore((s) => s.sarDetections);
  const alerts = useTerminalStore((s) => s.alerts);
  const hotspots = useTerminalStore((s) => s.hotspots);
  const conclusions = useTerminalStore((s) => s.conclusions);
  const graphData = useTerminalStore((s) => s.graphData);
  const extraLayers = useTerminalStore((s) => s.extraLayers);
  const health = useTerminalStore((s) => s.health);

  const selection = useTerminalStore((s) => s.selection);
  const focusedAlert = useTerminalStore((s) => s.focusedAlert);
  const setSelection = useTerminalStore((s) => s.setSelection);
  const setFocusedAlert = useTerminalStore((s) => s.setFocusedAlert);
  const setHoverTooltip = useTerminalStore((s) => s.setHoverTooltip);

  const tV = useTerminalStore((s) => s.tV);
  const tK = useTerminalStore((s) => s.tK);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const playing = useTerminalStore((s) => s.playing);
  const livePush = useTerminalStore((s) => s.livePush);
  const setLiveClockMs = useTerminalStore((s) => s.setLiveClockMs);
  const effectiveTk = lockTk ? tV : tK;

  // 1-second real-time motion tick for browser-side SGP4 satellite propagation & dead-reckoning
  useEffect(() => {
    const id = window.setInterval(() => {
      const ts = Date.now();
      setNowTickMs(ts);
      setLiveClockMs(ts);
    }, 1000);
    return () => window.clearInterval(id);
  }, [setLiveClockMs]);

  const isLiveClockMode = useMemo(() => {
    if (lockTk || playing) return false;
    const tvMs = new Date(tV).getTime();
    const maxEvMs = health?.data_bounds.max_event_time
      ? new Date(health.data_bounds.max_event_time).getTime()
      : tvMs;
    if (Number.isNaN(tvMs)) return false;
    return (
      livePush &&
      (Math.abs(nowTickMs - tvMs) < 900_000 || Math.abs(maxEvMs - tvMs) < 300_000)
    );
  }, [lockTk, playing, livePush, tV, health?.data_bounds.max_event_time, nowTickMs]);

  const motionRefMs = useMemo(() => {
    if (isLiveClockMode) return nowTickMs;
    const tvMs = new Date(tV).getTime();
    return Number.isNaN(tvMs) ? nowTickMs : tvMs;
  }, [isLiveClockMode, nowTickMs, tV]);

  // Real browser-side SGP4 orbital propagation every 1s via satellite.js
  const liveOrbits = useMemo(
    () => propagateSatellitesSgp4(orbits, motionRefMs, 45, 90),
    [orbits, motionRefMs]
  );

  // Silky 2° geodesic globe subdivision
  const globeView = useMemo(() => new GlobeView({ id: "globe", resolution: 180 }), []);

  const sanctionedMmsiSet = useMemo(() => {
    const set = new Set<string>();
    for (const al of alerts) {
      if (al.alert_type === "sanctioned_or_dark_vessel" && al.evidence?.mmsi) {
        set.add(String(al.evidence.mmsi));
      }
    }
    return set;
  }, [alerts]);

  const visibleEvents = useMemo(() => {
    if (!snapshot) return [];
    const wideZoom = viewState.zoom < 3.2;
    return snapshot.events.filter((e) => {
      if (e.lat === null || e.lon === null) return false;
      if (e.source_id === "usgs_eq" || e.source_id === "ign_eq") return layers.quakes;
      if (e.source_id === "gdelt_events") {
        if (!layers.gdelt) return false;
        // Keep wide global view calm — show only higher-severity or selected/linked events
        if (wideZoom && (e.severity ?? 0) < 72 && selection?.kind !== "event") return false;
        return true;
      }
      if (e.source_id === "nasa_firms") return layers.firms && !wideZoom;
      if (e.source_id === "gdacs" || e.source_id === "nasa_eonet" || e.source_id === "safecast")
        return layers.globalHazards && !wideZoom;
      if (e.event_type === "cyber_outage" || e.event_type === "internet_outage")
        return layers.cyber;
      return true;
    });
  }, [snapshot, layers, viewState.zoom, selection?.kind]);

  const coarseEvents = useMemo(
    () =>
      visibleEvents.filter(
        (e) => e.geo_precision === "country" || e.geo_precision === "admin1"
      ),
    [visibleEvents]
  );

  const visibleEntities = useMemo(() => {
    if (!snapshot) return [];
    const wideZoom = viewState.zoom < 3.0;
    return snapshot.entities.filter((e) => {
      if (e.entity_type === "power_plant" || e.entity_type === "substation")
        return layers.powerPoints;
      if (
        e.entity_type === "landing_point" ||
        e.entity_type === "sdr_receiver" ||
        e.entity_type === "camera"
      )
        return layers.globalInfra && !wideZoom;
      // On wide global view show only flagship strategic nodes so continents breathe
      if (wideZoom && !MAJOR_NODE_NAMES.has(e.name)) return false;
      return layers.infraCore;
    });
  }, [snapshot, layers.infraCore, layers.powerPoints, layers.globalInfra, viewState.zoom]);

  // Honest dead-reckoning for live aircraft (opensky, <=180s) & vessels (AIS, <=900s)
  const { animatedTracks, trackDrMap } = useMemo(() => {
    const map = new Map<string, DeadReckonResult>();
    if (!snapshot) return { animatedTracks: [] as TrackItem[], trackDrMap: map };
    const out: TrackItem[] = [];
    for (const tr of snapshot.tracks) {
      if (tr.kind === "aircraft" ? !layers.opensky : !layers.ais) continue;
      const spdMs = tr.kind === "aircraft" ? tr.velocity : tr.velocity * KTS_TO_MS;
      const maxSec = tr.kind === "aircraft" ? MAX_AIR_EXTRAP_SEC : MAX_SEA_EXTRAP_SEC;
      const dr = deadReckon(tr.lat, tr.lon, tr.heading_deg, spdMs, tr.event_time, motionRefMs, maxSec);
      map.set(`${tr.kind}:${tr.track_id}`, dr);
      if (dr.isExtrapolated) {
        out.push({
          ...tr,
          lat: dr.lat,
          lon: dr.lon,
          trail:
            tr.trail.length >= 1
              ? [...tr.trail, [dr.lon, dr.lat]]
              : [
                  [dr.rawLon, dr.rawLat],
                  [dr.lon, dr.lat],
                ],
        });
      } else {
        out.push(tr);
      }
    }
    return { animatedTracks: out, trackDrMap: map };
  }, [snapshot, layers.opensky, layers.ais, motionRefMs]);

  // Honest dead-reckoning for adsb.lol aircraft (<=180s)
  const { animatedAdsb, adsbDrMap } = useMemo(() => {
    const map = new Map<string, DeadReckonResult>();
    if (!extraLayers || !layers.adsbMil) {
      return { animatedAdsb: [] as AdsbAircraft[], adsbDrMap: map };
    }
    const out: AdsbAircraft[] = [];
    for (const a of extraLayers.adsb_aircraft) {
      const spdMs = a.gs_kn !== null ? a.gs_kn * KTS_TO_MS : 0;
      const dr = deadReckon(
        a.lat,
        a.lon,
        a.track_deg,
        spdMs,
        a.event_time,
        motionRefMs,
        MAX_AIR_EXTRAP_SEC
      );
      map.set(a.icao24, dr);
      out.push(dr.isExtrapolated ? { ...a, lat: dr.lat, lon: dr.lon } : a);
    }
    return { animatedAdsb: out, adsbDrMap: map };
  }, [extraLayers, layers.adsbMil, motionRefMs]);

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
  }, [vectors, layers]);

  const aoiBoxFeature = useMemo(() => {
    if (globalScope) return null;
    const aoi = aois.find((a) => a.aoi_id === selectedAoi);
    if (!aoi) return null;
    const [minLon, minLat, maxLon, maxLat] = aoi.bbox;
    return {
      type: "Feature" as const,
      properties: {},
      geometry: {
        type: "Polygon" as const,
        coordinates: [
          [[minLon, minLat], [maxLon, minLat], [maxLon, maxLat], [minLon, maxLat], [minLon, minLat]],
        ],
      },
    };
  }, [aois, selectedAoi, globalScope]);

  const h3Counts = useMemo(() => {
    const map = new Map<string, number>();
    for (const e of visibleEvents) if (e.h3_r5) map.set(e.h3_r5, (map.get(e.h3_r5) ?? 0) + 1);
    for (const tr of animatedTracks) if (tr.h3_r5) map.set(tr.h3_r5, (map.get(tr.h3_r5) ?? 0) + 1);
    return Array.from(map.entries()).map(([hex, count]) => ({ hex, count }));
  }, [visibleEvents, animatedTracks]);

  // Unified real geo-located relationship arcs from /api/graph, /api/conclusions & /api/snapshot
  const { unifiedEdges, nodeLabelByKey, nodePosByKey } = useMemo(() => {
    const edges: UnifiedMapEdge[] = [];
    const seen = new Set<string>();
    const labelMap = new Map<string, string>();
    const posMap = new Map<string, [number, number]>();

    const pushEdge = (e: UnifiedMapEdge) => {
      if (e.srcKey === e.dstKey) return;
      if (haversineKm(e.srcPos[1], e.srcPos[0], e.dstPos[1], e.dstPos[0]) < 0.2) return;
      const pairKey = [e.srcKey, e.dstKey].sort().join("|") + "|" + e.relation;
      if (seen.has(pairKey)) return;
      seen.add(pairKey);
      edges.push(e);
      labelMap.set(e.srcKey, e.srcLabel);
      labelMap.set(e.dstKey, e.dstLabel);
      posMap.set(e.srcKey, e.srcPos);
      posMap.set(e.dstKey, e.dstPos);
    };

    const entityByName = new Map<string, { id: string; name: string; pos: [number, number] }>();
    if (snapshot?.entities) {
      for (const ent of snapshot.entities) {
        entityByName.set(ent.name.trim().toLowerCase(), {
          id: `entity:${ent.entity_id}`,
          name: ent.name,
          pos: [ent.lon, ent.lat],
        });
      }
    }
    const cableByName = new Map<string, { id: string; name: string; pos: [number, number] }>();
    if (vectors?.features) {
      for (const f of vectors.features) {
        const p = f.properties as Record<string, unknown> | null;
        if (String(p?.layer_type ?? "") !== "submarine_cable") continue;
        const nm = String(p?.name ?? "").trim();
        const mid = featureMidpoint(f);
        if (nm && mid) {
          cableByName.set(nm.toLowerCase(), {
            id: `cable:${String(p?.geom_id ?? nm)}`,
            name: nm,
            pos: mid,
          });
        }
      }
    }

    if (graphData) {
      const geoNodes = new Map(
        graphData.nodes
          .filter((n) => n.lat !== null && n.lon !== null)
          .map((n) => [n.id, n])
      );
      for (const ge of graphData.edges) {
        const src = geoNodes.get(ge.source);
        const dst = geoNodes.get(ge.target);
        if (!src || !dst) continue;
        let tier: "critical" | "watch" | "default" = "default";
        if (
          ge.relation === "TRACK_HIT" ||
          ge.group === "sanctions" ||
          isCriticalLevel(src.severity) ||
          isCriticalLevel(dst.severity)
        ) {
          tier = "critical";
        } else if (ge.relation === "EW_INTERFERENCE" || ge.group === "ew") {
          tier = "watch";
        }
        pushEdge({
          id: `g:${ge.id}`,
          srcKey: src.id,
          dstKey: dst.id,
          srcPos: [src.lon as number, src.lat as number],
          dstPos: [dst.lon as number, dst.lat as number],
          srcLabel: shortNodeLabel(src.label),
          dstLabel: shortNodeLabel(dst.label),
          relation: ge.relation,
          tier,
          score: ge.score ?? 0.6,
          origin: "graph",
        });
      }
    }

    const hotspotById = new Map<string, HotspotItem>();
    for (const hs of hotspots) hotspotById.set(hs.hotspot_id, hs);
    for (const c of conclusions) {
      if (!c.hotspot_id) continue;
      const hs = hotspotById.get(c.hotspot_id);
      if (!hs) continue;
      const hsKey = `hotspot:${hs.hotspot_id}`;
      const hsPos: [number, number] = [hs.lon, hs.lat];
      const tier: "critical" | "watch" | "default" = isCriticalLevel(c.confidence_tier)
        ? "critical"
        : isWatchLevel(c.confidence_tier)
          ? "watch"
          : "default";
      const refs = [...(c.linked_entities ?? []), ...(c.exposed_infrastructure ?? [])];
      for (const ref of refs) {
        const keyNorm = (ref.name ?? "").trim().toLowerCase();
        if (!keyNorm) continue;
        const match = entityByName.get(keyNorm) ?? cableByName.get(keyNorm);
        if (!match) continue;
        pushEdge({
          id: `c:${c.conclusion_id}:${match.id}`,
          srcKey: hsKey,
          dstKey: match.id,
          srcPos: hsPos,
          dstPos: match.pos,
          srcLabel: shortNodeLabel(hs.name),
          dstLabel: shortNodeLabel(match.name),
          relation: c.confidence_tier,
          tier,
          score: 0.78,
          origin: "conclusion",
        });
      }
    }

    if (layers.infraArcs && snapshot) {
      for (const l of snapshot.event_entity_links) {
        pushEdge({
          id: `ee:${l.id}`,
          srcKey: `event:${l.event_id}`,
          dstKey: `entity:${l.entity_id}`,
          srcPos: l.src_pos,
          dstPos: l.dst_pos,
          srcLabel: shortNodeLabel(l.relation_type),
          dstLabel: shortNodeLabel(l.entity_name),
          relation: l.relation_type,
          tier: "default",
          score: l.score,
          origin: "snapshot",
        });
      }
    }
    if (layers.eventArcs && snapshot) {
      for (const l of snapshot.event_links) {
        pushEdge({
          id: `ev:${l.id}`,
          srcKey: `event:${l.src_event_id}`,
          dstKey: `event:${l.dst_event_id}`,
          srcPos: l.src_pos,
          dstPos: l.dst_pos,
          srcLabel: shortNodeLabel(l.relation_type),
          dstLabel: shortNodeLabel(l.method_version),
          relation: l.relation_type,
          tier: "default",
          score: l.score,
          origin: "snapshot",
        });
      }
    }

    return { unifiedEdges: edges, nodeLabelByKey: labelMap, nodePosByKey: posMap };
  }, [graphData, hotspots, conclusions, snapshot, vectors, layers.infraArcs, layers.eventArcs]);

  const selectedFocusKey = useMemo<string | null>(() => {
    if (focusedAlert) return `alert:${focusedAlert.id}`;
    if (!selection) return null;
    switch (selection.kind) {
      case "entity":
        return `entity:${selection.data.entity_id}`;
      case "event":
        return `event:${selection.data.id}`;
      case "track":
        return selection.data.kind === "vessel"
          ? `vessel:${selection.data.track_id}`
          : `track:${selection.data.track_id}`;
      case "alert":
        return `alert:${selection.data.id}`;
      case "hotspot":
        return `hotspot:${selection.data.hotspot_id}`;
      case "graph_node":
        return selection.data.id;
      case "entity_link":
        return `entity:${selection.data.entity_id}`;
      case "event_link":
        return `event:${selection.data.src_event_id}`;
      default:
        return null;
    }
  }, [focusedAlert, selection]);

  const activeFocusKey = hoveredFocusKey ?? selectedFocusKey;

  const spotlight = useMemo(() => {
    if (!activeFocusKey) return null;
    const adj = new Map<string, UnifiedMapEdge[]>();
    for (const e of unifiedEdges) {
      if (!adj.has(e.srcKey)) adj.set(e.srcKey, []);
      if (!adj.has(e.dstKey)) adj.set(e.dstKey, []);
      adj.get(e.srcKey)!.push(e);
      adj.get(e.dstKey)!.push(e);
    }

    const hitEdgeIds = new Set<string>();
    const hitNodeKeys = new Set<string>([activeFocusKey]);
    const hop1 = adj.get(activeFocusKey) ?? [];

    for (const e of hop1) {
      hitEdgeIds.add(e.id);
      hitNodeKeys.add(e.srcKey);
      hitNodeKeys.add(e.dstKey);
    }
    if (hop1.length > 0 && hop1.length <= 6) {
      for (const nk of Array.from(hitNodeKeys)) {
        if (nk === activeFocusKey) continue;
        const hop2 = (adj.get(nk) ?? []).slice(0, 3);
        for (const e2 of hop2) {
          hitEdgeIds.add(e2.id);
          hitNodeKeys.add(e2.srcKey);
          hitNodeKeys.add(e2.dstKey);
        }
      }
    }

    const edges = unifiedEdges.filter((e) => hitEdgeIds.has(e.id));
    // Single primary critical arc when highlighted (highest-score or first critical edge)
    const primaryEdge =
      edges.find((e) => e.tier === "critical") ??
      edges.slice().sort((a, b) => b.score - a.score)[0] ??
      null;

    const badges: FocusNodeBadge[] = [];
    for (const nk of hitNodeKeys) {
      const pos = nodePosByKey.get(nk);
      const lbl = nodeLabelByKey.get(nk);
      if (!pos || !lbl) continue;
      const tier =
        nk === activeFocusKey
          ? edges.some((e) => e.tier === "critical")
            ? "critical"
            : edges.some((e) => e.tier === "watch")
              ? "watch"
              : "default"
          : edges.find((e) => e.srcKey === nk || e.dstKey === nk)?.tier ?? "default";
      badges.push({ key: nk, label: lbl, pos, tier });
    }

    let chainLabel: string | null = null;
    if (edges.length > 0) {
      const rootLabel = nodeLabelByKey.get(activeFocusKey) ?? activeFocusKey.split(":").slice(1).join(":");
      const first = primaryEdge ?? edges[0];
      const other1 = first.srcKey === activeFocusKey ? first.dstLabel : first.srcLabel;
      const second = edges.find(
        (e) =>
          e.id !== first.id &&
          ((e.srcKey === first.dstKey && e.dstKey !== activeFocusKey) ||
            (e.dstKey === first.srcKey && e.srcKey !== activeFocusKey))
      );
      if (second) {
        const other2 =
          second.srcKey === first.dstKey || second.srcKey === first.srcKey
            ? second.dstLabel
            : second.srcLabel;
        chainLabel = `${shortNodeLabel(rootLabel)} → ${other1} → ${other2}`;
      } else if (edges.length === 1) {
        chainLabel = `${shortNodeLabel(rootLabel)} → ${other1} · ${first.relation}`;
      } else {
        chainLabel = `${shortNodeLabel(rootLabel)} · ${edges.length} links (${other1} + ${edges.length - 1})`;
      }
    }

    return {
      activeFocusKey,
      primaryEdgeId: primaryEdge?.id ?? null,
      hitEdgeIds,
      hitNodeKeys,
      edges,
      badges,
      chainLabel,
    };
  }, [activeFocusKey, unifiedEdges, nodeLabelByKey, nodePosByKey]);

  const readableSatLabels = useMemo(() => {
    return liveOrbits.filter((s) => {
      if (Math.abs(s.lat) > 72 && viewState.zoom < 3.5) return false;
      const distDeg = haversineKm(viewState.latitude, viewState.longitude, s.lat, s.lon) / 111.32;
      if (viewState.zoom < 3.0 && distDeg > 78) return false;
      return true;
    });
  }, [liveOrbits, viewState.latitude, viewState.longitude, viewState.zoom]);

  const deckLayers = useMemo<LayersList>(() => {
    const out: LayersList = [];
    const hasSpotlight =
      spotlight !== null && (spotlight.edges.length > 0 || activeFocusKey !== null);
    const dim = (keep: boolean) => (!hasSpotlight || keep ? 1.0 : 0.14);
    const useVectorWide = basemap === "offline" || (basemap === "dark" && viewState.zoom < 5.0);

    // 1. Crisp Cartography: #090B0E Ocean, #161B22 Land, #2D3542 Coastlines, 15°–30° Graticule
    if (useVectorWide) {
      out.push(
        new GeoJsonLayer({
          id: "matte-ocean-sphere",
          data: OCEAN_SPHERE,
          filled: true,
          stroked: false,
          getFillColor: [...CLR_OCEAN, 255],
        }),
        new GeoJsonLayer({
          id: "vector-land-50m",
          data: COUNTRIES_GEOJSON,
          filled: true,
          stroked: true,
          getFillColor: [...CLR_LAND, 255],
          getLineColor: [...CLR_COAST, 255],
          lineWidthMinPixels: 0.85,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    } else {
      const tileUrl = basemap === "satellite" ? ESRI_IMAGERY_URL : ESRI_DARK_GRAY_URL;
      const labelsUrl = basemap === "satellite" ? ESRI_LABELS_URL : ESRI_DARK_GRAY_REF_URL;
      out.push(
        new TileLayer({
          id: `basemap-${basemap}`,
          data: tileUrl,
          minZoom: 0,
          maxZoom: 16,
          tileSize: 256,
          renderSubLayers: (props) => {
            const [[west, south], [east, north]] = props.tile.boundingBox;
            return new BitmapLayer(props, {
              data: undefined,
              image: props.data,
              bounds: [west, south, east, north],
              parameters: GROUND_OVERLAY_PARAMS,
            });
          },
        })
      );
      if (viewState.zoom < 6.0) {
        out.push(
          new GeoJsonLayer({
            id: "polar-caps",
            data: { type: "FeatureCollection", features: [NORTH_POLAR_CAP, SOUTH_POLAR_CAP] },
            filled: true,
            stroked: false,
            getFillColor: [...CLR_LAND, 255],
            parameters: GROUND_OVERLAY_PARAMS,
          })
        );
      }
      if (showLabelsOverlay) {
        out.push(
          new TileLayer({
            id: `labels-${basemap}`,
            data: labelsUrl,
            minZoom: 0,
            maxZoom: 16,
            tileSize: 256,
            opacity: basemap === "satellite" ? 0.4 : 0.52,
            renderSubLayers: (props) => {
              const [[west, south], [east, north]] = props.tile.boundingBox;
              return new BitmapLayer(props, {
                data: undefined,
                image: props.data,
                bounds: [west, south, east, north],
                parameters: GROUND_OVERLAY_PARAMS,
              });
            },
          })
        );
      }
    }

    // Subtle 15°–30° hairline graticule
    if (viewState.zoom < 6.8) {
      out.push(
        new PathLayer<{ path: [number, number][]; major?: boolean }>({
          id: "graticule-grid",
          data: GRATICULE_PATHS,
          getPath: (d) => d.path,
          getColor: (d) => (d.major ? [66, 77, 94, 115] : [45, 53, 66, 80]),
          widthMinPixels: 0.6,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }

    // 2. Sentinel-2 L2A AOI Overlay
    if (s2Enabled && s2Scene) {
      const effS2Opacity =
        viewState.zoom > 11.5
          ? s2Opacity * Math.max(0.1, 1 - (viewState.zoom - 11.5) * 0.45)
          : s2Opacity;
      out.push(
        new BitmapLayer({
          id: `s2-${s2Scene.scene_id}`,
          image: `/api/imagery/${s2Scene.artifact_id}/image?t_k=${encodeURIComponent(effectiveTk)}`,
          bounds: s2Scene.bbox,
          opacity: effS2Opacity,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }

    // 3. Geodesic Airspace Outlines & Reference Infrastructure (strict 3-tone)
    if (filteredVectorFeatures.length > 0) {
      const inCubaTheater =
        selectedAoi === "cuba_florida_strait" || selectedAoi === "cuba_caribbean_theater";
      out.push(
        new GeoJsonLayer({
          id: "infra-vectors",
          data: { type: "FeatureCollection", features: filteredVectorFeatures },
          filled: true,
          stroked: true,
          parameters: GROUND_OVERLAY_PARAMS,
          getFillColor: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const lt = String(p?.layer_type ?? "");
            if (lt === "military_zone") {
              if (p?.kind === "airspace_fir") {
                return p?.fir_id === "MUFH" ? [...CLR_CRIMSON, 10] : [0, 0, 0, 0];
              }
              return [...CLR_CRIMSON, Math.round(14 * dim(false))];
            }
            if (lt === "anchorage") return [...CLR_STEEL, Math.round(14 * dim(false))];
            return [0, 0, 0, 0];
          },
          getLineColor: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const lt = String(p?.layer_type ?? "");
            const gid = String(p?.geom_id ?? "");
            const nm = String(p?.name ?? "");
            const hov = hoveredGeomId !== null && gid === hoveredGeomId;
            if (lt === "submarine_cable") {
              if (hov) return [...CLR_BONE, 235];
              if (inCubaTheater && isFeaturedCubaCable(gid, nm)) {
                return [...CLR_BONE, Math.round(170 * dim(false))];
              }
              return [...CLR_STEEL, Math.round(48 * dim(false))];
            }
            if (lt === "pipeline" || lt === "power_line") {
              return hov ? [...CLR_BONE, 210] : [...CLR_STEEL, Math.round(72 * dim(false))];
            }
            if (lt === "military_zone") {
              if (p?.kind === "airspace_fir") {
                return p?.fir_id === "MUFH"
                  ? [...CLR_CRIMSON, Math.round(195 * dim(false))]
                  : [...CLR_STEEL, Math.round(62 * dim(false))];
              }
              return [...CLR_CRIMSON, Math.round(130 * dim(false))];
            }
            return [...CLR_STEEL, Math.round(60 * dim(false))];
          },
          getLineWidth: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const gid = String(p?.geom_id ?? "");
            const nm = String(p?.name ?? "");
            if (hoveredGeomId !== null && gid === hoveredGeomId) return 2.0;
            if (p?.kind === "airspace_fir") return p?.fir_id === "MUFH" ? 1.35 : 0.7;
            if (inCubaTheater && isFeaturedCubaCable(gid, nm)) return 1.5;
            return String(p?.layer_type ?? "") === "submarine_cable" ? 0.7 : 0.9;
          },
          lineWidthUnits: "pixels",
          lineWidthMinPixels: 0.65,
          updateTriggers: {
            getLineColor: [hoveredGeomId, hasSpotlight, inCubaTheater],
            getLineWidth: [hoveredGeomId, inCubaTheater],
          },
          pickable: true,
          onClick: (info: PickingInfo<Feature>) => {
            const p = info.object?.properties as Record<string, unknown> | undefined;
            if (p?.kind === "airspace_fir" && info.coordinate && info.coordinate.length >= 2) {
              onEmptyClick(info.coordinate[1], info.coordinate[0]);
            }
          },
          onHover: (info: PickingInfo<Feature>) => {
            const p = info.object?.properties as Record<string, unknown> | undefined;
            setHoveredGeomId(p ? String(p.geom_id ?? "") : null);
            setHoverTooltip(
              p
                ? {
                    x: info.x,
                    y: info.y,
                    text: `${String(p.name ?? p.layer_type)}\n[${String(p.layer_type)}]`,
                  }
                : null
            );
          },
        })
      );
      if (inCubaTheater && layers.cables && viewState.zoom >= 4.0 && viewState.zoom <= 8.5) {
        out.push(
          new TextLayer<{ label: string; pos: [number, number] }>({
            id: "cuba-cable-labels",
            data: [
              { label: "ALBA-1", pos: [-73.8, 17.6] },
              { label: "ARIMAO", pos: [-79.9, 20.6] },
              { label: "MUFH FIR · CZIB-2026-10", pos: [-80.6, 22.1] },
            ],
            characterSet: "auto",
            getPosition: (d) => d.pos,
            getText: (d) => d.label,
            getSize: 9,
            getColor: [...CLR_BONE, 225],
            getBackgroundColor: [16, 19, 24, 228],
            background: true,
            backgroundPadding: [4, 2],
            fontFamily: "JetBrains Mono Variable, ui-monospace, monospace",
          })
        );
      }
    }

    // 4. AOI Boundary
    if (layers.aoiBox && aoiBoxFeature) {
      out.push(
        new GeoJsonLayer({
          id: "aoi-box",
          data: aoiBoxFeature,
          filled: false,
          stroked: true,
          getLineColor: [...CLR_STEEL, 110],
          lineWidthMinPixels: 0.9,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }

    // 5. H3 Density Hexes (cool steel)
    if (layers.h3Hex && h3Counts.length > 0) {
      out.push(
        new H3HexagonLayer<{ hex: string; count: number }>({
          id: "h3-hex-density",
          data: h3Counts,
          getHexagon: (d) => d.hex,
          getFillColor: (d) => [...CLR_STEEL, Math.min(82, 16 + d.count * 11)],
          getLineColor: [...CLR_STEEL, 110],
          lineWidthMinPixels: 0.7,
          extruded: false,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }

    // 6. GPSJam H3 r4 Interference (amber watch state)
    if (layers.gpsjam && extraLayers && extraLayers.gpsjam_cells.length > 0) {
      out.push(
        new H3HexagonLayer<GpsJamCell>({
          id: "gpsjam-h3-layer",
          data: extraLayers.gpsjam_cells,
          getHexagon: (d) => d.h3_hex,
          extruded: false,
          filled: true,
          stroked: true,
          parameters: GROUND_OVERLAY_PARAMS,
          getFillColor: (d) => {
            const keep = spotlight ? spotlight.hitNodeKeys.has(`gpsjam:${d.h3_hex}`) : true;
            const alpha = Math.min(135, Math.round(38 + d.score * 82));
            return [...CLR_AMBER, keep ? alpha : Math.round(alpha * 0.14)];
          },
          getLineColor: (d) => {
            const keep = spotlight ? spotlight.hitNodeKeys.has(`gpsjam:${d.h3_hex}`) : true;
            return [...CLR_AMBER, keep ? 145 : 22];
          },
          lineWidthMinPixels: 0.75,
          updateTriggers: {
            getFillColor: [activeFocusKey],
            getLineColor: [activeFocusKey],
          },
          pickable: true,
          onHover: (info: PickingInfo<GpsJamCell>) => {
            if (!info.object) {
              setHoveredFocusKey(null);
              setHoverTooltip(null);
              return;
            }
            const g = info.object;
            setHoveredFocusKey(`gpsjam:${g.h3_hex}`);
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `GPSJam ${g.h3_hex}\nInterference ${(g.score * 100).toFixed(1)}% (bad=${g.bad}/good=${g.good})\n${g.event_time.slice(0, 10)} daily agg`,
            });
          },
        })
      );
    }

    // 7. Coarse Geo Rings (amber watch hairline)
    if (layers.uncertaintyRings && coarseEvents.length > 0) {
      out.push(
        new ScatterplotLayer<EventItem>({
          id: "coarse-rings",
          data: coarseEvents,
          getPosition: (d) => [d.lon as number, d.lat as number],
          getRadius: (d) => Math.min(d.geo_radius_m ?? 75_000, 120_000),
          filled: false,
          stroked: true,
          getLineColor: [...CLR_AMBER, 105],
          lineWidthMinPixels: 0.9,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }

    // 8. Weather Wind Vectors
    if (layers.weather && weather.length > 0 && viewState.zoom >= 5.5) {
      out.push(
        new IconLayer<WeatherPoint>({
          id: "weather-wind",
          data: weather,
          opacity: dim(false) * 0.55,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.windArrow,
          getAngle: (d) => -((d.wind_direction_10m_deg ?? 0) + 180),
          getSize: (d) => 12 + Math.min(9, (d.wind_speed_10m_ms ?? 0) * 0.9),
          sizeMinPixels: 10,
          sizeMaxPixels: 20,
          pickable: true,
          onHover: (info: PickingInfo<WeatherPoint>) => {
            if (!info.object) {
              setHoverTooltip(null);
              return;
            }
            const w = info.object;
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `WIND ${w.wind_speed_10m_ms?.toFixed(1) ?? "?"} m/s @ ${Math.round(w.wind_direction_10m_deg ?? 0)}°\nWAVE ${w.wave_height_m?.toFixed(2) ?? "—"}m · SST ${w.sea_surface_temp_c?.toFixed(1) ?? "—"}°C`,
            });
          },
        })
      );
    }

    // 9. Hairline Geodesic Relationship Arcs (1 crisp crimson primary link when highlighted)
    if (unifiedEdges.length > 0) {
      out.push(
        new ArcLayer<UnifiedMapEdge>({
          id: "unified-relation-arcs",
          data: unifiedEdges,
          greatCircle: true,
          numSegments: 64,
          wrapLongitude: true,
          getSourcePosition: (d) => d.srcPos,
          getTargetPosition: (d) => d.dstPos,
          getSourceColor: (d) => {
            if (spotlight) {
              if (!spotlight.hitEdgeIds.has(d.id)) return [...CLR_STEEL, 8];
              if (d.id === spotlight.primaryEdgeId && d.tier === "critical") return [...CLR_CRIMSON, 245];
              if (d.tier === "watch") return [...CLR_AMBER, 220];
              return [...CLR_BONE, 210];
            }
            const baseRgb = d.tier === "critical" ? CLR_CRIMSON : CLR_STEEL;
            return [...baseRgb, d.tier === "critical" ? 72 : 34];
          },
          getTargetColor: (d) => {
            if (spotlight) {
              if (!spotlight.hitEdgeIds.has(d.id)) return [...CLR_STEEL, 6];
              if (d.id === spotlight.primaryEdgeId && d.tier === "critical") return [...CLR_CRIMSON, 230];
              if (d.tier === "watch") return [...CLR_AMBER, 190];
              return [...CLR_STEEL, 190];
            }
            return [...CLR_STEEL, d.tier === "critical" ? 54 : 24];
          },
          getWidth: (d) => {
            if (spotlight) {
              if (!spotlight.hitEdgeIds.has(d.id)) return 0.4;
              if (d.id === spotlight.primaryEdgeId) return 2.1;
              return 1.3;
            }
            return d.tier === "critical" ? 1.0 : 0.75;
          },
          getHeight: (d) => (spotlight?.hitEdgeIds.has(d.id) ? 0.2 : 0.13),
          updateTriggers: {
            getSourceColor: [activeFocusKey],
            getTargetColor: [activeFocusKey],
            getWidth: [activeFocusKey],
            getHeight: [activeFocusKey],
          },
          pickable: true,
          onClick: (info: PickingInfo<UnifiedMapEdge>) => {
            if (!info.object) return;
            const e = info.object;
            setHoveredFocusKey(e.srcKey);
            setHoveredEdgeChain(`${e.srcLabel} → ${e.dstLabel} · ${e.relation}`);
          },
          onHover: (info: PickingInfo<UnifiedMapEdge>) => {
            if (!info.object) {
              setHoveredEdgeChain(null);
              setHoverTooltip(null);
              return;
            }
            const e = info.object;
            setHoveredEdgeChain(`${e.srcLabel} → ${e.dstLabel} · ${e.relation}`);
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${e.srcLabel} → ${e.dstLabel}\n${e.relation} · ${e.origin} (${Math.round(e.score * 100)}%)`,
            });
          },
        })
      );
    }

    // 10. Real-Time SGP4 Satellites + Delicate Dashed Ground Tracks & Nadir Cones
    if (layers.orbits && liveOrbits.length > 0) {
      const orbitSegs = liveOrbits.flatMap((s) =>
        s.ground_track_segments.flatMap((rawSeg) =>
          toDashedSegments(rawSeg, 2, 1).map((seg) => ({
            name: s.name,
            seg,
            constellation: s.constellation,
          }))
        )
      );
      out.push(
        new PathLayer<{ name: string; seg: [number, number][]; constellation: string }>({
          id: "orbit-tracks",
          data: orbitSegs,
          opacity: dim(selection?.kind === "orbit"),
          getPath: (d) => d.seg,
          getColor: [...CLR_BONE, 78],
          widthMinPixels: viewState.zoom < 4.5 ? 0.85 : 0.7,
        }),
        new ScatterplotLayer<OrbitSat>({
          id: "orbit-footprints",
          data: liveOrbits,
          opacity: dim(selection?.kind === "orbit"),
          getPosition: (d) => [d.lon, d.lat],
          getRadius: (d) => d.footprint_radius_m,
          filled: true,
          stroked: true,
          getFillColor: [...CLR_BONE, 10],
          getLineColor: [...CLR_STEEL, 82],
          lineWidthMinPixels: 0.7,
        }),
        new IconLayer<OrbitSat>({
          id: "orbit-sats",
          data: liveOrbits,
          opacity: dim(selection?.kind === "orbit"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => getSatelliteIcon(d.name, d.constellation),
          getSize: 24,
          sizeMinPixels: 18,
          sizeMaxPixels: 28,
          pickable: true,
          onClick: (info: PickingInfo<OrbitSat>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "orbit", data: info.object }, false);
            }
          },
          onHover: (info: PickingInfo<OrbitSat>) => {
            if (!info.object) {
              setHoverTooltip(null);
              return;
            }
            const s = info.object;
            const srcTag = s.tle_line1 && s.tle_line2 ? "SGP4 live" : "server prop";
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${s.name} (NORAD ${s.norad_id})\n${srcTag} · alt ${s.alt_km} km · v ${s.vel_kms} km/s`,
            });
          },
        }),
        new TextLayer<OrbitSat>({
          id: "orbit-labels",
          data: readableSatLabels,
          opacity: dim(selection?.kind === "orbit"),
          getPosition: (d) => [d.lon, d.lat],
          getText: (d) => `${shortSatLabel(d.name)} ${Math.round(d.alt_km)}km`,
          characterSet: "auto",
          getSize: 8.5,
          getColor: [...CLR_BONE, 215],
          getBackgroundColor: [16, 19, 24, 224],
          background: true,
          backgroundPadding: [3, 1.5],
          getPixelOffset: [0, -18],
          fontFamily: "JetBrains Mono Variable, ui-monospace, monospace",
        })
      );
    }

    // 11. S-1 CFAR Detections (Preview)
    if (layers.sar && sarDetections.length > 0) {
      out.push(
        new IconLayer<SarDetection>({
          id: "sar-detections",
          data: sarDetections,
          opacity: dim(selection?.kind === "sar"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.sarTarget,
          getSize: 18,
          sizeMinPixels: 12,
          sizeMaxPixels: 22,
          pickable: true,
          onClick: (info: PickingInfo<SarDetection>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "sar", data: info.object }, false);
            }
          },
          onHover: (info: PickingInfo<SarDetection>) => {
            if (!info.object) {
              setHoverTooltip(null);
              return;
            }
            const d = info.object;
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `S-1 CFAR (Preview)\nsnr=${d.snr_db ?? "?"} dB · score=${d.score}`,
            });
          },
        })
      );
    }

    // 12. Infrastructure Entities
    if (visibleEntities.length > 0) {
      out.push(
        new IconLayer<EntityItem>({
          id: "osm-infra-icons",
          data: visibleEntities,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => getEntityIcon(d.entity_type),
          getColor: (d) => {
            const keep = spotlight ? spotlight.hitNodeKeys.has(`entity:${d.entity_id}`) : true;
            return [255, 255, 255, keep ? 240 : 28];
          },
          getSize: (d) => (MAJOR_NODE_NAMES.has(d.name) ? 18 : 13),
          sizeMinPixels: 10,
          sizeMaxPixels: 22,
          updateTriggers: { getColor: [activeFocusKey] },
          pickable: true,
          onClick: (info: PickingInfo<EntityItem>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "entity", data: info.object }, false);
            }
          },
          onHover: (info: PickingInfo<EntityItem>) => {
            if (!info.object) {
              setHoveredFocusKey(null);
              setHoverTooltip(null);
              return;
            }
            setHoveredFocusKey(`entity:${info.object.entity_id}`);
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${info.object.name}\n${info.object.entity_type.toUpperCase()}`,
            });
          },
        })
      );
      if (viewState.zoom >= 8.0) {
        const lbls = visibleEntities.filter(
          (e) =>
            (viewState.zoom >= 10.4 && e.entity_type !== "landing_point") ||
            (MAJOR_NODE_NAMES.has(e.name) && e.name !== "Royal Air Force Gibraltar") ||
            (viewState.zoom >= 10.0 && e.name === "Royal Air Force Gibraltar")
        );
        out.push(
          new TextLayer<EntityItem>({
            id: "osm-labels",
            data: lbls,
            opacity: dim(selection?.kind === "entity"),
            characterSet: "auto",
            getPosition: (d) => [d.lon, d.lat],
            getText: (d) => shortNodeLabel(d.name),
            getSize: 9,
            getColor: [...CLR_BONE, 225],
            getBackgroundColor: [16, 19, 24, 228],
            background: true,
            backgroundPadding: [3, 1.5],
            getPixelOffset: [0, 15],
            fontFamily: "Inter Variable, system-ui, sans-serif",
          })
        );
      }
    }

    // 13. Events & Subtle Seismic Rings
    if (visibleEvents.length > 0) {
      const tvMs = motionRefMs;
      const quakes = visibleEvents.filter(
        (e) => e.source_id === "usgs_eq" || e.source_id === "ign_eq"
      );
      const ageAlpha = (iso: string): number => {
        const dtMs = tvMs - new Date(iso).getTime();
        if (dtMs <= 86_400_000) return 225;
        if (dtMs <= 7 * 86_400_000) return 145;
        return 80;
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
              return Math.max(2800, Math.pow(Math.max(1, mag), 2.15) * 1600);
            },
            radiusMinPixels: 5,
            radiusMaxPixels: 34,
            filled: true,
            stroked: true,
            getFillColor: (d) => [...CLR_AMBER, Math.round(ageAlpha(d.event_time) * 0.1)],
            getLineColor: (d) => [...CLR_AMBER, ageAlpha(d.event_time)],
            lineWidthMinPixels: 0.9,
          })
        );
      }
      out.push(
        new IconLayer<EventItem>({
          id: "events-icons",
          data: visibleEvents,
          getPosition: (d) => [d.lon as number, d.lat as number],
          getIcon: (d) => getEventIcon(d.source_id, d.event_type),
          getColor: (d) => {
            const keep = spotlight ? spotlight.hitNodeKeys.has(`event:${d.id}`) : true;
            return [255, 255, 255, keep ? ageAlpha(d.event_time) : 22];
          },
          getSize: (d) =>
            d.source_id === "usgs_eq" || d.source_id === "ign_eq" ? 22 : 16,
          sizeMinPixels: 12,
          sizeMaxPixels: 26,
          updateTriggers: { getColor: [activeFocusKey] },
          pickable: true,
          onClick: (info: PickingInfo<EventItem>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "event", data: info.object }, false);
            }
          },
          onHover: (info: PickingInfo<EventItem>) => {
            if (!info.object) {
              setHoveredFocusKey(null);
              setHoverTooltip(null);
              return;
            }
            setHoveredFocusKey(`event:${info.object.id}`);
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${info.object.source_id.toUpperCase()} [${info.object.geo_precision}]\n${info.object.summary ?? info.object.logical_key}`,
            });
          },
        })
      );
    }

    // 14. Live Dead-Reckoned Tracks (hairline geometric hulls & silhouettes; zero giant blobs)
    if (animatedTracks.length > 0) {
      if (layers.trails) {
        const trails = animatedTracks.filter((tr) => tr.trail.length >= 2);
        if (trails.length > 0) {
          out.push(
            new PathLayer<TrackItem>({
              id: "track-trails",
              data: trails,
              opacity: dim(selection?.kind === "track" || focusedAlert !== null),
              getPath: (d) => d.trail,
              getColor: (d) =>
                sanctionedMmsiSet.has(d.track_id)
                  ? [...CLR_CRIMSON, 215]
                  : [...CLR_STEEL, d.kind === "aircraft" ? 115 : 88],
              widthMinPixels: 1.0,
            })
          );
        }
      }

      out.push(
        new IconLayer<TrackItem>({
          id: "track-icons",
          data: animatedTracks,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => {
            if (d.kind === "vessel") {
              return sanctionedMmsiSet.has(d.track_id)
                ? ICONS.vesselSanctioned
                : ICONS.vessel;
            }
            return d.squawk && EMERGENCY_SQUAWKS.has(d.squawk)
              ? ICONS.aircraftAlert
              : ICONS.aircraftCivil;
          },
          getColor: (d) => {
            const key = `${d.kind}:${d.track_id}`;
            const keep = spotlight ? spotlight.hitNodeKeys.has(key) : true;
            const dr = trackDrMap.get(key);
            const baseA = dr?.isStale ? 158 : 245;
            return [255, 255, 255, keep ? baseA : 28];
          },
          getAngle: (d) => -d.heading_deg,
          getSize: (d) => {
            if (sanctionedMmsiSet.has(d.track_id)) return 26;
            return d.kind === "vessel" ? 14 : 20;
          },
          sizeMinPixels: 10,
          sizeMaxPixels: 30,
          updateTriggers: { getColor: [activeFocusKey] },
          pickable: true,
          onClick: (info: PickingInfo<TrackItem>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "track", data: info.object }, false);
            }
          },
          onHover: (info: PickingInfo<TrackItem>) => {
            if (!info.object) {
              setHoveredFocusKey(null);
              setHoverTooltip(null);
              return;
            }
            const t = info.object;
            const key = `${t.kind}:${t.track_id}`;
            setHoveredFocusKey(key);
            const dr = trackDrMap.get(key);
            const sancTag = sanctionedMmsiSet.has(t.track_id) ? "[OFAC SDN] " : "";
            const spd =
              t.kind === "aircraft"
                ? `${Math.round(t.velocity * 1.94384)} kt`
                : `${t.velocity.toFixed(1)} kn`;
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${sancTag}${t.label} (${t.track_id})\n${t.kind === "aircraft" ? formatFlightLevel(t.altitude_m) : "AIS"} · ${spd} · hdg ${Math.round(t.heading_deg)}°\n${formatAgeLabel(dr)}`,
            });
          },
        })
      );
    }

    // 15. adsb.lol Military / Tanker / Regional ADS-B
    if (animatedAdsb.length > 0) {
      out.push(
        new IconLayer<AdsbAircraft>({
          id: "adsb-mil-layer",
          data: animatedAdsb,
          opacity:
            focusedAlert?.alert_type === "ew_jamming_candidate" ? 1.0 : dim(selection?.kind === "adsb"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => {
            if (d.squawk && EMERGENCY_SQUAWKS.has(d.squawk)) return ICONS.aircraftAlert;
            if (isTankerOrIsr(d.aircraft_type)) return ICONS.aircraftTanker;
            return d.is_military ? ICONS.aircraftMil : ICONS.aircraftCivil;
          },
          getAngle: (d) => -(d.track_deg ?? 0),
          getSize: (d) => (isTankerOrIsr(d.aircraft_type) ? 21 : d.is_military ? 19 : 16),
          sizeMinPixels: 11,
          sizeMaxPixels: 24,
          pickable: true,
          onClick: (info: PickingInfo<AdsbAircraft>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "adsb", data: info.object }, false);
            }
          },
          onHover: (info: PickingInfo<AdsbAircraft>) => {
            if (!info.object) {
              setHoverTooltip(null);
              return;
            }
            const a = info.object;
            const dr = adsbDrMap.get(a.icao24);
            const tag = isTankerOrIsr(a.aircraft_type)
              ? "[TANKER/ISR] "
              : a.is_military
                ? "[MIL] "
                : "";
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${tag}${a.callsign ?? a.icao24} (${a.aircraft_type ?? "?"})\nReg ${a.registration ?? "?"} · ${a.alt_baro_ft ?? "?"} ft · NACp ${a.nac_p ?? "?"}\n${formatAgeLabel(dr)}`,
            });
          },
        })
      );
    }

    // 16. Global Dynamic & Theater Hotspots (precision flat reticle icons)
    if (layers.alertBeacons && hotspots.length > 0) {
      out.push(
        new IconLayer<HotspotItem>({
          id: "hotspot-reticles",
          data: hotspots,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) =>
            isCriticalLevel(d.level) ? ICONS.reticleCritical : ICONS.reticleWatch,
          getColor: (d) => {
            const keep = spotlight ? spotlight.hitNodeKeys.has(`hotspot:${d.hotspot_id}`) : true;
            return [255, 255, 255, keep ? 235 : 28];
          },
          getSize: (d) => (isCriticalLevel(d.level) ? 24 : 19),
          sizeMinPixels: 13,
          sizeMaxPixels: 28,
          updateTriggers: { getColor: [activeFocusKey] },
          pickable: true,
          onClick: (info: PickingInfo<HotspotItem>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "hotspot", data: info.object }, false);
            }
          },
          onHover: (info: PickingInfo<HotspotItem>) => {
            if (!info.object) {
              setHoveredFocusKey(null);
              setHoverTooltip(null);
              return;
            }
            const h = info.object;
            setHoveredFocusKey(`hotspot:${h.hotspot_id}`);
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `[${h.level}] ${h.name}\nScore ${Math.round(h.score)} · ${h.signal_domains.join(", ")}`,
            });
          },
        })
      );
    }

    // 17. Fusion Alert Markers (precision flat reticles, zero bulky blobs)
    if (layers.alertBeacons && alerts.length > 0) {
      const geoAlerts = alerts.filter((a) => a.lat !== null && a.lon !== null && !a.suppressed_reason);
      if (geoAlerts.length > 0) {
        out.push(
          new IconLayer<FusionAlert>({
            id: "fusion-alert-reticles",
            data: geoAlerts,
            getPosition: (d) => [d.lon as number, d.lat as number],
            getIcon: (d) =>
              d.severity === "critical" || d.alert_type === "sanctioned_or_dark_vessel"
                ? ICONS.reticleCritical
                : ICONS.reticleWatch,
            getColor: (d) => {
              const keep = spotlight ? spotlight.hitNodeKeys.has(`alert:${d.id}`) : true;
              return [255, 255, 255, keep ? 245 : 26];
            },
            getSize: (d) => (d.severity === "critical" ? 26 : 20),
            sizeMinPixels: 14,
            sizeMaxPixels: 30,
            updateTriggers: { getColor: [activeFocusKey] },
            pickable: true,
            onClick: (info: PickingInfo<FusionAlert>) => {
              if (info.object) onFocusAlert(info.object);
            },
            onHover: (info: PickingInfo<FusionAlert>) => {
              if (!info.object) {
                setHoveredFocusKey(null);
                setHoverTooltip(null);
                return;
              }
              const al = info.object;
              setHoveredFocusKey(`alert:${al.id}`);
              setHoverTooltip({
                x: info.x,
                y: info.y,
                text: `[${al.severity.toUpperCase()} · ${Math.round(al.score)}] ${al.title}\nClick to focus & inspect dossier`,
              });
            },
          })
        );
      }
    }

    // 18. Spotlight Endpoint Rings + Vertical Leader Callout Labels
    if (spotlight && spotlight.badges.length > 0 && spotlight.edges.length > 0) {
      out.push(
        new ScatterplotLayer<FocusNodeBadge>({
          id: "spotlight-endpoint-rings",
          data: spotlight.badges,
          getPosition: (d) => d.pos,
          getRadius: (d) => (d.key === spotlight.activeFocusKey ? 18_000 : 10_000),
          radiusMinPixels: 5,
          radiusMaxPixels: 16,
          filled: false,
          stroked: true,
          getLineColor: (d) =>
            d.key === spotlight.activeFocusKey
              ? [...CLR_BONE, 245]
              : d.tier === "critical"
                ? [...CLR_CRIMSON, 235]
                : d.tier === "watch"
                  ? [...CLR_AMBER, 220]
                  : [...CLR_BONE, 195],
          lineWidthMinPixels: 1.4,
        }),
        new TextLayer<FocusNodeBadge>({
          id: "spotlight-leader-stems",
          data: spotlight.badges.slice(0, 8),
          characterSet: ["│"],
          getPosition: (d) => d.pos,
          getText: () => "│",
          getSize: 11,
          getColor: (d) =>
            d.tier === "critical" ? [...CLR_CRIMSON, 210] : [...CLR_STEEL, 200],
          getPixelOffset: [0, -13],
          fontFamily: "JetBrains Mono Variable, ui-monospace, monospace",
        }),
        new TextLayer<FocusNodeBadge>({
          id: "spotlight-endpoint-labels",
          data: spotlight.badges.slice(0, 8),
          characterSet: "auto",
          getPosition: (d) => d.pos,
          getText: (d) => d.label,
          getSize: 9,
          getColor: [...CLR_BONE, 245],
          getBackgroundColor: [16, 19, 24, 238],
          background: true,
          backgroundPadding: [5, 2.5],
          getPixelOffset: [0, -28],
          fontFamily: "Inter Variable, system-ui, sans-serif",
        })
      );
    }

    // 19. Focused Alert Precision Reticle Ring
    if (focusedAlert && focusedAlert.lat !== null && focusedAlert.lon !== null) {
      out.push(
        new ScatterplotLayer<FusionAlert>({
          id: "focused-alert-halo",
          data: [focusedAlert],
          getPosition: (d) => [d.lon as number, d.lat as number],
          getRadius: 36_000,
          radiusMinPixels: 18,
          radiusMaxPixels: 44,
          filled: false,
          stroked: true,
          getLineColor: [...CLR_BONE, 235],
          lineWidthMinPixels: 1.25,
        })
      );
    }

    return out;
  }, [
    basemap,
    showLabelsOverlay,
    s2Enabled,
    s2Scene,
    s2Opacity,
    effectiveTk,
    motionRefMs,
    filteredVectorFeatures,
    layers,
    aoiBoxFeature,
    h3Counts,
    coarseEvents,
    weather,
    liveOrbits,
    readableSatLabels,
    sarDetections,
    visibleEntities,
    visibleEvents,
    animatedTracks,
    trackDrMap,
    animatedAdsb,
    adsbDrMap,
    extraLayers,
    alerts,
    hotspots,
    sanctionedMmsiSet,
    unifiedEdges,
    spotlight,
    activeFocusKey,
    hoveredGeomId,
    selection,
    focusedAlert,
    selectedAoi,
    viewState.zoom,
    setSelection,
    setFocusedAlert,
    setHoverTooltip,
    onFocusAlert,
    onEmptyClick,
  ]);

  const floatingChain = hoveredEdgeChain ?? spotlight?.chainLabel ?? null;

  return (
    <>
      {/* Subtle physical-instrument atmospheric horizon limb behind the globe */}
      {viewState.zoom < 3.6 && <div className="globe-atmosphere" aria-hidden="true" />}

      <div
        className={`globe-layer-host ${basemap === "dark" && viewState.zoom >= 5.0 ? "dim-basemap" : ""}`}
      >
        <DeckGL
          views={globeView}
          viewState={viewState}
          onViewStateChange={({
            viewState: next,
            interactionState,
          }: {
            viewState: unknown;
            interactionState?: { isDragging?: boolean; isPanning?: boolean; isZooming?: boolean };
          }) => {
            setViewState(next as typeof viewState);
            if (
              interactionState?.isDragging ||
              interactionState?.isPanning ||
              interactionState?.isZooming
            ) {
              setActivePresetId(null);
            }
          }}
          controller={true}
          layers={deckLayers}
          onClick={(info) => {
            if (!info.object && info.coordinate && info.coordinate.length >= 2) {
              onEmptyClick(info.coordinate[1], info.coordinate[0]);
            }
          }}
        />
      </div>

      {/* Whisper-quiet top-left Theater switcher (only when LayerDock is collapsed) */}
      {!layerDockOpen && (
        <div className="globe-theater-chip">
          <select
            className="theater-select"
            aria-label="Select theater view"
            value={activePresetId ?? ""}
            onChange={(e) => {
              const p = CAMERA_PRESETS.find((x) => x.id === e.target.value);
              if (!p) return;
              setSelectedAoi(p.aoi);
              setActivePresetId(p.id);
              setGlobalScope(p.global);
              setViewState(p.view);
            }}
          >
            {!activePresetId && <option value="">Custom View</option>}
            {CAMERA_PRESETS.map((p) => (
              <option key={p.id} value={p.id}>
                {p.label}
              </option>
            ))}
          </select>
          <ChevronDown size={11} strokeWidth={1.35} className="theater-select-icon" />
        </div>
      )}

      {/* Minimal Floating Link-Chain Callout */}
      {floatingChain && (
        <div className="link-chain-pill" role="status" aria-live="polite">
          <span
            className="legend-dot"
            style={{
              background: spotlight?.edges.some((e) => e.tier === "critical")
                ? "#C93B43"
                : spotlight?.edges.some((e) => e.tier === "watch")
                  ? "#C78A2E"
                  : "#E6EAF0",
            }}
          />
          <span>{floatingChain}</span>
        </div>
      )}

      {/* Ultra-slim Matte Camera Controls (bottom-left above footer) */}
      <div className="cam-stack">
        <button
          type="button"
          className="cam-btn"
          aria-label="Zoom in"
          onClick={() => {
            setActivePresetId(null);
            setViewState((v) => ({ ...v, zoom: Math.min(v.maxZoom, v.zoom + 0.8) }));
          }}
        >
          <Plus size={13} strokeWidth={1.35} />
        </button>
        <button
          type="button"
          className="cam-btn"
          aria-label="Zoom out"
          onClick={() => {
            setActivePresetId(null);
            setViewState((v) => ({ ...v, zoom: Math.max(v.minZoom, v.zoom - 0.8) }));
          }}
        >
          <Minus size={13} strokeWidth={1.35} />
        </button>
        <button
          type="button"
          className="cam-btn"
          aria-label="Reset camera"
          title="Reset camera"
          onClick={resetCamera}
        >
          <Crosshair size={12} strokeWidth={1.35} />
        </button>
      </div>

      {/* Non-overlapping Footer Row: Minimal 3-Tone Legend + Attribution */}
      <div className="globe-footer-bar">
        <div className="globe-legend-bar">
          <span className="legend-item">
            <span className="legend-dot" style={{ background: "#C93B43" }} />
            Critical / OFAC
          </span>
          <span className="legend-item">
            <span className="legend-dot" style={{ background: "#C78A2E" }} />
            Watch / EW
          </span>
          <span className="legend-item">
            <span className="legend-dot" style={{ background: "#7C8798" }} />
            Air / AIS / Sat
          </span>
          <span className="legend-item">
            <span className="legend-line" style={{ background: "#7C8798" }} />
            Arc ({unifiedEdges.length})
          </span>
        </div>

        <div className="globe-attribution">
          {basemap === "offline" || (basemap === "dark" && viewState.zoom < 5.0)
            ? "© Natural Earth 50m"
            : "© Esri"}{" "}
          · Copernicus · Digitraffic · CelesTrak
        </div>
      </div>
    </>
  );
}
