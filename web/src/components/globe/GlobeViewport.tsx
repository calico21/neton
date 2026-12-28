import { useEffect, useMemo, useState } from "react";
import { DeckGL } from "@deck.gl/react";
import { FlyToInterpolator, GlobeView, LinearInterpolator } from "@deck.gl/core";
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
  FeedItem,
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

const CARTO_KEY = import.meta.env.VITE_CARTO_API_KEY as string | undefined;
const CARTO_KEY_QS = CARTO_KEY ? `?key=${encodeURIComponent(CARTO_KEY)}` : "";
const CARTO_DARK_NOLABELS_URL =
  `https://basemaps.cartocdn.com/dark_nolabels/{z}/{x}/{y}@2x.png${CARTO_KEY_QS}`;
const CARTO_DARK_LABELS_URL =
  `https://basemaps.cartocdn.com/dark_only_labels/{z}/{x}/{y}@2x.png${CARTO_KEY_QS}`;
const ESRI_IMAGERY_URL =
  "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}";
const ESRI_LABELS_URL =
  "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}";

// Restrained High-Craft Palette RGB
const CLR_LAND: [number, number, number] = [20, 24, 32];
const CLR_COAST: [number, number, number] = [47, 57, 71];
const CLR_CRIMSON: [number, number, number] = [201, 59, 67];
const CLR_AMBER: [number, number, number] = [199, 138, 46];
const CLR_SAND: [number, number, number] = [201, 179, 140];
const CLR_STEEL: [number, number, number] = [142, 162, 184];
const CLR_BONE: [number, number, number] = [220, 227, 236];

const POLAR_CAPS: { pos: [number, number] }[] = [
  { pos: [0, 90] },
  { pos: [0, -90] },
];

const GROUND_OVERLAY_PARAMS = {
  depthWriteEnabled: false,
  depthCompare: "always" as const,
};

// Strict allowlist of meaningful relationship arc types (no generic centroid/noise streaks!)
const ALLOWED_ARC_RELATIONS = new Set([
  "IMPACTS_CHOKEPOINT",
  "SUPPLY_CHAIN_EXPOSURE",
  "SANCTION_MATCH",
  "SANCTIONED_BY",
  "TRACK_HIT",
  "CORPORATE_EDGE",
  "CORROBORATES",
  "CONCLUSION",
]);

const STRATEGIC_LONG_RELATIONS = new Set([
  "SANCTION_MATCH",
  "SANCTIONED_BY",
  "TRACK_HIT",
  "CORPORATE_EDGE",
  "CORROBORATES",
]);

const UNIQUE_OPERATIONAL_LABELS = new Set([
  "Strait of Gibraltar TSS Center",
  "Tangier Med Port",
  "MacDill AFB",
  "NAS Key West",
  "Cecil Airport",
  "Guantánamo Bay Naval Base",
  "Florida Strait Chokepoint",
  "Windward Passage",
  "Yucatán Channel",
  "Old Bahama Channel",
  "San Antonio de los Baños Airfield",
]);

function isValidCoord(lon: number, lat: number): boolean {
  if (!Number.isFinite(lon) || !Number.isFinite(lat)) return false;
  if (Math.abs(lat) > 90 || Math.abs(lon) > 180) return false;
  // Reject Null Island (0, 0) placeholders
  if (Math.abs(lat) < 0.05 && Math.abs(lon) < 0.05) return false;
  return true;
}

function toDashedSegments(pts: [number, number][], dashPts = 2, gapPts = 1): [number, number][][] {
  const out: [number, number][][] = [];
  const step = Math.max(2, dashPts + gapPts);
  for (let i = 0; i + 1 < pts.length; i += step) {
    const end = Math.min(pts.length, i + dashPts);
    if (end - i >= 2) out.push(pts.slice(i, end));
  }
  return out;
}

function ringToDashedPaths(ring: number[][]): [number, number][][] {
  const pts: [number, number][] = [];
  for (const p of ring) {
    if (Array.isArray(p) && p.length >= 2) pts.push([p[0], p[1]]);
  }
  const segs: [number, number][][] = [];
  for (let i = 0; i + 1 < pts.length; i++) {
    const [x1, y1] = pts[i];
    const [x2, y2] = pts[i + 1];
    const dist = haversineKm(y1, x1, y2, x2);
    const steps = Math.max(2, Math.min(18, Math.round(dist / 28)));
    for (let s = 0; s < steps; s += 2) {
      const t0 = s / steps;
      const t1 = Math.min(1, (s + 1) / steps);
      segs.push([
        [x1 + (x2 - x1) * t0, y1 + (y2 - y1) * t0],
        [x1 + (x2 - x1) * t1, y1 + (y2 - y1) * t1],
      ]);
    }
  }
  return segs;
}

function extractDashedBorderFromFeature(f: Feature): [number, number][][] {
  const g = f.geometry;
  if (!g) return [];
  if (g.type === "Polygon" && g.coordinates[0]) {
    return ringToDashedPaths(g.coordinates[0] as number[][]);
  }
  if (g.type === "MultiPolygon") {
    const out: [number, number][][] = [];
    for (const poly of g.coordinates) {
      if (poly[0]) out.push(...ringToDashedPaths(poly[0] as number[][]));
    }
    return out;
  }
  return [];
}

function featureCentroid(f: Feature): [number, number] | null {
  const g = f.geometry;
  if (!g) return null;
  let ring: number[][] = [];
  if (g.type === "Polygon" && g.coordinates[0]) ring = g.coordinates[0] as number[][];
  else if (g.type === "MultiPolygon" && g.coordinates[0]?.[0]) ring = g.coordinates[0][0] as number[][];
  if (ring.length === 0) return null;
  let sumX = 0;
  let sumY = 0;
  for (const pt of ring) {
    sumX += pt[0];
    sumY += pt[1];
  }
  return [sumX / ring.length, sumY / ring.length];
}

function sanitizeTrail(pts: [number, number][]): [number, number][][] {
  const recent = pts.length > 10 ? pts.slice(-10) : pts;
  if (recent.length < 2) return [];
  const segs: [number, number][][] = [[recent[0]]];
  for (let i = 1; i < recent.length; i++) {
    const prev = recent[i - 1];
    const cur = recent[i];
    if (haversineKm(prev[1], prev[0], cur[1], cur[0]) > 35) {
      segs.push([cur]);
    } else {
      segs[segs.length - 1].push(cur);
    }
  }
  return segs.filter((s) => s.length >= 2);
}

function buildParallelRing(lat: number, segments = 180): [number, number][] {
  const pts: [number, number][] = [];
  for (let i = 0; i <= segments; i++) pts.push([-180 + (360 * i) / segments, lat]);
  return pts;
}

function buildMeridianLine(lon: number, segments = 90): [number, number][] {
  const pts: [number, number][] = [];
  for (let i = 0; i <= segments; i++) pts.push([lon, -82 + (164 * i) / segments]);
  return pts;
}

const GRATICULE_PATHS: { path: [number, number][]; major?: boolean }[] = [
  ...[-60, -30, 0, 30, 60].map((lat) => ({
    path: buildParallelRing(lat, 180),
    major: lat === 0,
  })),
  ...Array.from({ length: 12 }, (_, idx) => -180 + idx * 30).map((lon) => ({
    path: buildMeridianLine(lon, 72),
    major: lon === 0,
  })),
];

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

function isCriticalLevel(level: string | undefined | null): boolean {
  const up = (level ?? "").toUpperCase();
  return up === "CRITICAL" || up === "L4_CONFIRMED" || up.includes("OFAC") || up.includes("SANCTION");
}

function isElevatedLevel(level: string | undefined | null): boolean {
  const up = (level ?? "").toUpperCase();
  return up === "HIGH" || up.startsWith("L2") || up.startsWith("L3") || up === "L4_UNCORROBORATED";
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
  distKm: number;
  origin: "graph" | "conclusion";
}

interface FocusNodeBadge {
  key: string;
  label: string;
  pos: [number, number];
  tier: "critical" | "watch" | "default";
}

interface MildClusterDot {
  id: string;
  pos: [number, number];
  count: number;
  sampleTitle: string;
  item?: FusionAlert | HotspotItem;
  itemKind?: "alert" | "hotspot";
}

interface GlobeViewportProps {
  onEmptyClick: (lat: number, lon: number) => void;
  onFocusAlert: (al: FusionAlert) => void;
}

export function GlobeViewport({ onEmptyClick, onFocusAlert }: GlobeViewportProps) {
  const [hoveredGeomId, setHoveredGeomId] = useState<string | null>(null);
  const [hoveredFocusKey, setHoveredFocusKey] = useState<string | null>(null);
  const [hoveredEdgeChain, setHoveredEdgeChain] = useState<string | null>(null);
  // Decoupled 1s orbit timer (only rebuilds orbit/track layers, NEVER basemap/airspace/arcs/alerts!)
  const [orbitTickMs, setOrbitTickMs] = useState(() => Date.now());

  const basemap = useTerminalStore((s) => s.basemap);
  const showLabelsOverlay = useTerminalStore((s) => s.showLabelsOverlay);
  const s2Enabled = useTerminalStore((s) => s.s2Enabled);
  const s2Scene = useTerminalStore((s) => s.s2Scene);
  const s2Opacity = useTerminalStore((s) => s.s2Opacity);
  const layers = useTerminalStore((s) => s.layers);
  const alertFilter = useTerminalStore((s) => s.alertFilter);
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
  const viewportAircraft = useTerminalStore((s) => s.viewportAircraft);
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

  // Clean 1s timer strictly for live orbit/DR propagation (does NOT rebuild static map layers!)
  useEffect(() => {
    const id = window.setInterval(() => {
      const ts = Date.now();
      setOrbitTickMs(ts);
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
      (Math.abs(orbitTickMs - tvMs) < 900_000 || Math.abs(maxEvMs - tvMs) < 300_000)
    );
  }, [lockTk, playing, livePush, tV, health?.data_bounds.max_event_time, orbitTickMs]);

  const motionRefMs = useMemo(() => {
    if (isLiveClockMode) return orbitTickMs;
    const tvMs = new Date(tV).getTime();
    return Number.isNaN(tvMs) ? orbitTickMs : tvMs;
  }, [isLiveClockMode, orbitTickMs, tV]);

  const liveOrbits = useMemo(
    () => propagateSatellitesSgp4(orbits, motionRefMs, 45, 90),
    [orbits, motionRefMs]
  );

  // Use clean 2° geodesic globe subdivision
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

  // Pair real CZIB / NOTAM feed_items by FIR code for rich airspace tooltips
  const czibByFir = useMemo(() => {
    const map = new Map<string, FeedItem>();
    for (const item of extraLayers?.feed_items ?? []) {
      const fir = String(item.metadata?.fir ?? "").toUpperCase();
      if (fir) map.set(fir, item);
    }
    return map;
  }, [extraLayers]);

  // Strict, clean, deduplicated geo-located relationship arcs
  const { unifiedEdges, nodeLabelByKey, nodePosByKey, linkedEntityIds, linkedEventIds, linkedVesselIds } = useMemo(() => {
    const edges: UnifiedMapEdge[] = [];
    const seenPairs = new Set<string>();
    const labelMap = new Map<string, string>();
    const posMap = new Map<string, [number, number]>();
    const entIds = new Set<string>();
    const evIds = new Set<string>();
    const vslIds = new Set<string>();

    const recordKey = (k: string) => {
      if (k.startsWith("entity:")) entIds.add(k.slice(7));
      else if (k.startsWith("event:")) evIds.add(k.slice(6));
      else if (k.startsWith("vessel:")) vslIds.add(k.slice(7));
    };

    const pushEdge = (e: UnifiedMapEdge) => {
      if (e.srcKey === e.dstKey) return;
      if (!isValidCoord(e.srcPos[0], e.srcPos[1]) || !isValidCoord(e.dstPos[0], e.dstPos[1])) return;
      if (e.distKm < 5) return;
      // Enforce realistic distance sanity cap unless strategic sanction/corporate/corroborates link
      if (e.distKm > 3800 && !STRATEGIC_LONG_RELATIONS.has(e.relation)) return;
      // Bidirectional dedup: treat A→B and B→A as one edge
      const pairKey = [e.srcKey, e.dstKey].sort().join("||");
      if (seenPairs.has(pairKey)) return;
      seenPairs.add(pairKey);
      edges.push(e);
      labelMap.set(e.srcKey, e.srcLabel);
      labelMap.set(e.dstKey, e.dstLabel);
      posMap.set(e.srcKey, e.srcPos);
      posMap.set(e.dstKey, e.dstPos);
      recordKey(e.srcKey);
      recordKey(e.dstKey);
    };

    const entityByName = new Map<string, { id: string; name: string; pos: [number, number] }>();
    if (snapshot?.entities) {
      for (const ent of snapshot.entities) {
        if (!isValidCoord(ent.lon, ent.lat)) continue;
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
        if (nm && mid && isValidCoord(mid[0], mid[1])) {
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
          .filter((n) => {
            if (n.lat === null || n.lon === null) return false;
            // Never connect generic country centroids
            if (n.kind === "country") return false;
            if (String(n.meta?.geo_precision ?? "") === "country") return false;
            return isValidCoord(n.lon, n.lat);
          })
          .map((n) => [n.id, n])
      );
      for (const ge of graphData.edges) {
        if (!ALLOWED_ARC_RELATIONS.has(ge.relation)) continue;
        const src = geoNodes.get(ge.source);
        const dst = geoNodes.get(ge.target);
        if (!src || !dst) continue;
        const distKm = haversineKm(src.lat as number, src.lon as number, dst.lat as number, dst.lon as number);
        let tier: "critical" | "watch" | "default" = "default";
        if (
          ge.relation === "TRACK_HIT" ||
          ge.relation === "SANCTION_MATCH" ||
          ge.relation === "SANCTIONED_BY" ||
          ge.group === "sanctions" ||
          isCriticalLevel(src.severity) ||
          isCriticalLevel(dst.severity)
        ) {
          tier = "critical";
        } else if (ge.group === "ew" || isElevatedLevel(src.severity) || isElevatedLevel(dst.severity)) {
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
          distKm,
          origin: "graph",
        });
      }
    }

    const hotspotById = new Map<string, HotspotItem>();
    for (const hs of hotspots) hotspotById.set(hs.hotspot_id, hs);
    for (const c of conclusions) {
      if (!c.hotspot_id) continue;
      const hs = hotspotById.get(c.hotspot_id);
      if (!hs || !isValidCoord(hs.lon, hs.lat)) continue;
      const hsKey = `hotspot:${hs.hotspot_id}`;
      const hsPos: [number, number] = [hs.lon, hs.lat];
      const tier: "critical" | "watch" | "default" = isCriticalLevel(c.confidence_tier)
        ? "critical"
        : isElevatedLevel(c.confidence_tier)
          ? "watch"
          : "default";
      const refs = [...(c.linked_entities ?? []), ...(c.exposed_infrastructure ?? [])];
      for (const ref of refs) {
        const keyNorm = (ref.name ?? "").trim().toLowerCase();
        if (!keyNorm) continue;
        const match = entityByName.get(keyNorm) ?? cableByName.get(keyNorm);
        if (!match) continue;
        const distKm = haversineKm(hsPos[1], hsPos[0], match.pos[1], match.pos[0]);
        pushEdge({
          id: `c:${c.conclusion_id}:${match.id}`,
          srcKey: hsKey,
          dstKey: match.id,
          srcPos: hsPos,
          dstPos: match.pos,
          srcLabel: shortNodeLabel(hs.name),
          dstLabel: shortNodeLabel(match.name),
          relation: "CONCLUSION",
          tier,
          score: 0.85,
          distKm,
          origin: "conclusion",
        });
      }
    }

    // Sort highest priority first (critical > watch > default, then score)
    edges.sort((a, b) => {
      const r = (t: string) => (t === "critical" ? 3 : t === "watch" ? 2 : 1);
      if (r(b.tier) !== r(a.tier)) return r(b.tier) - r(a.tier);
      return b.score - a.score;
    });

    return {
      unifiedEdges: edges,
      nodeLabelByKey: labelMap,
      nodePosByKey: posMap,
      linkedEntityIds: entIds,
      linkedEventIds: evIds,
      linkedVesselIds: vslIds,
    };
  }, [graphData, hotspots, conclusions, snapshot, vectors]);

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
    const primaryEdge = edges.find((e) => e.tier === "critical") ?? edges[0] ?? null;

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
      const rootLabel =
        nodeLabelByKey.get(activeFocusKey) ?? activeFocusKey.split(":").slice(1).join(":");
      const first = primaryEdge ?? edges[0];
      const other1 = first.srcKey === activeFocusKey ? first.dstLabel : first.srcLabel;
      chainLabel =
        edges.length === 1
          ? `${shortNodeLabel(rootLabel)} → ${other1} · ${first.relation}`
          : `${shortNodeLabel(rootLabel)} · ${edges.length} links (${other1} + ${edges.length - 1})`;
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

  // Display top <=25 resting arcs globally; full connected chain when a node is selected/hovered
  const displayedArcs = useMemo(() => {
    if (!layers.infraArcs) return [];
    if (spotlight && spotlight.edges.length > 0) return spotlight.edges;
    return unifiedEdges.slice(0, 25);
  }, [layers.infraArcs, spotlight, unifiedEdges]);

  // Split vector features into dedicated Airspace/NOTAM FIR layer vs general infra vectors
  const { airspaceFeatures, airspaceDashedPaths, airspaceLabels, infraVectorFeatures } = useMemo(() => {
    const air: Feature[] = [];
    const dashed: { path: [number, number][]; active: boolean }[] = [];
    const labels: { label: string; pos: [number, number]; active: boolean }[] = [];
    const infra: Feature[] = [];

    for (const f of vectors?.features ?? []) {
      const p = f.properties as Record<string, unknown> | null;
      const lt = String(p?.layer_type ?? "");
      if (p?.kind === "airspace_fir") {
        air.push(f);
        const isActive = Boolean(p?.czib);
        if (isActive) {
          for (const seg of extractDashedBorderFromFeature(f)) {
            dashed.push({ path: seg, active: true });
          }
        }
        const c = featureCentroid(f);
        if (c && isActive) {
          labels.push({
            label: `${String(p?.fir_id ?? "")} · ${String(p?.czib ?? "ADVISORY")}`,
            pos: c,
            active: true,
          });
        }
        continue;
      }
      if (
        (lt === "submarine_cable" && layers.cables) ||
        (lt === "pipeline" && layers.pipelines) ||
        (lt === "power_line" && layers.powerLines) ||
        ((lt === "rail" || lt === "highway") && layers.transport) ||
        ((lt === "anchorage" || lt === "military_zone") && layers.zones)
      ) {
        infra.push(f);
      }
    }
    return {
      airspaceFeatures: air,
      airspaceDashedPaths: dashed,
      airspaceLabels: labels,
      infraVectorFeatures: infra,
    };
  }, [vectors, layers.cables, layers.pipelines, layers.powerLines, layers.transport, layers.zones]);

  // Filtered GPSJam cells (n_obs >= 10 & Kp < 5.0)
  const filteredGpsJam = useMemo(() => {
    if (!layers.gpsjam || !extraLayers) return [];
    const kp = extraLayers.space_weather?.kp_index ?? 0;
    if (kp >= 5.0) return [];
    return extraLayers.gpsjam_cells.filter((g) => g.bad + g.good >= 10);
  }, [layers.gpsjam, extraLayers]);

  // 3-Tier Progressive Alert / Hotspot Hierarchy
  const { criticalAlerts, elevatedAlerts, mildDots } = useMemo(() => {
    const critA: (FusionAlert | HotspotItem)[] = [];
    const elevA: (FusionAlert | HotspotItem)[] = [];
    const rawMild: { lat: number; lon: number; title: string; item: FusionAlert | HotspotItem; kind: "alert" | "hotspot" }[] = [];

    for (const al of alerts) {
      if (al.suppressed_reason || al.lat === null || al.lon === null) continue;
      if (isCriticalLevel(al.severity) || al.alert_type === "sanctioned_or_dark_vessel") {
        critA.push(al);
      } else if (isElevatedLevel(al.severity)) {
        elevA.push(al);
      } else {
        rawMild.push({ lat: al.lat, lon: al.lon, title: al.title, item: al, kind: "alert" });
      }
    }
    for (const hs of hotspots) {
      if (isCriticalLevel(hs.level)) critA.push(hs);
      else if (isElevatedLevel(hs.level)) elevA.push(hs);
      else rawMild.push({ lat: hs.lat, lon: hs.lon, title: hs.name, item: hs, kind: "hotspot" });
    }

    // Cluster mild L1/medium notices on global zoom (z < 4.0) into quiet 3° dots
    const dots: MildClusterDot[] = [];
    if (viewState.zoom < 4.0) {
      const bins = new Map<string, MildClusterDot & { sumLat: number; sumLon: number }>();
      for (const m of rawMild) {
        const key = `${Math.round(m.lat / 3)}_${Math.round(m.lon / 3)}`;
        const cur = bins.get(key);
        if (cur) {
          cur.count += 1;
          cur.sumLat += m.lat;
          cur.sumLon += m.lon;
          cur.pos = [cur.sumLon / cur.count, cur.sumLat / cur.count];
        } else {
          bins.set(key, {
            id: `cl-${key}`,
            pos: [m.lon, m.lat],
            sumLat: m.lat,
            sumLon: m.lon,
            count: 1,
            sampleTitle: m.title,
            item: m.item,
            itemKind: m.kind,
          });
        }
      }
      for (const v of bins.values()) dots.push(v);
    } else {
      for (let i = 0; i < rawMild.length; i++) {
        const m = rawMild[i];
        dots.push({
          id: `m-${i}`,
          pos: [m.lon, m.lat],
          count: 1,
          sampleTitle: m.title,
          item: m.item,
          itemKind: m.kind,
        });
      }
    }

    return { criticalAlerts: critA, elevatedAlerts: elevA, mildDots: dots };
  }, [alerts, hotspots, viewState.zoom]);

  const visibleEvents = useMemo(() => {
    if (!snapshot) return [];
    const wideZoom = viewState.zoom < 3.2;
    const selectedEventId = selection?.kind === "event" ? selection.data.id : null;
    return snapshot.events.filter((e) => {
      if (e.lat === null || e.lon === null) return false;
      if (e.id === selectedEventId || linkedEventIds.has(e.id)) return true;
      if (e.source_id === "usgs_eq" || e.source_id === "ign_eq") return layers.quakes;
      if (e.source_id === "gdelt_events") {
        if (!layers.gdelt) return false;
        if (wideZoom && (e.severity ?? 0) < 72) return false;
        return true;
      }
      if (e.source_id === "nasa_firms") return layers.firms && !wideZoom;
      if (e.source_id === "gdacs" || e.source_id === "nasa_eonet" || e.source_id === "safecast")
        return layers.globalHazards && !wideZoom;
      if (e.event_type === "cyber_outage" || e.event_type === "internet_outage")
        return layers.cyber;
      return false;
    });
  }, [snapshot, layers, viewState.zoom, selection, linkedEventIds]);

  const visibleEntities = useMemo(() => {
    if (!snapshot) return [];
    const wideZoom = viewState.zoom < 3.0;
    const selectedEntityId = selection?.kind === "entity" ? selection.data.entity_id : null;
    return snapshot.entities.filter((e) => {
      if (e.entity_id === selectedEntityId || linkedEntityIds.has(e.entity_id)) return true;
      if (e.entity_type === "power_plant" || e.entity_type === "substation")
        return layers.powerPoints;
      if (
        e.entity_type === "landing_point" ||
        e.entity_type === "sdr_receiver" ||
        e.entity_type === "camera"
      )
        return layers.globalInfra && !wideZoom;
      if (!layers.infraCore) return false;
      if (wideZoom && !MAJOR_NODE_NAMES.has(e.name)) return false;
      return true;
    });
  }, [snapshot, layers.infraCore, layers.powerPoints, layers.globalInfra, viewState.zoom, selection, linkedEntityIds]);

  const mergedAdsbSource = useMemo(() => {
    const byHex = new Map<string, AdsbAircraft>();
    if (extraLayers) {
      for (const a of extraLayers.adsb_aircraft) byHex.set(a.icao24, a);
    }
    for (const a of viewportAircraft) byHex.set(a.icao24, a);
    return Array.from(byHex.values());
  }, [extraLayers, viewportAircraft]);

  // ====== DECOUPLED MEMOIZED LAYER GROUPS (zero tile flicker on 1s orbit tick!) ======

  const basemapLayers = useMemo<LayersList>(() => {
    const out: LayersList = [];
    if (basemap === "offline") {
      out.push(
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
      const tileUrl = basemap === "satellite" ? ESRI_IMAGERY_URL : CARTO_DARK_NOLABELS_URL;
      const labelsUrl = basemap === "satellite" ? ESRI_LABELS_URL : CARTO_DARK_LABELS_URL;
      out.push(
        new TileLayer({
          id: `basemap-${basemap}`,
          data: tileUrl,
          minZoom: 0,
          maxZoom: 16,
          tileSize: 256,
          maxRequests: 8,
          renderSubLayers: (props) => {
            const [[west, south], [east, north]] = props.tile.boundingBox;
            return new BitmapLayer(props, {
              data: undefined,
              image: props.data,
              bounds: [west, south, east, north],
              parameters: GROUND_OVERLAY_PARAMS,
            });
          },
        }),
        new ScatterplotLayer<{ pos: [number, number] }>({
          id: "polar-cap-discs",
          data: POLAR_CAPS,
          getPosition: (d) => d.pos,
          getRadius: 565_000,
          filled: true,
          stroked: false,
          getFillColor: basemap === "satellite" ? [14, 21, 31, 255] : [11, 14, 19, 255],
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
      if (showLabelsOverlay) {
        const labelOpacity = basemap === "satellite" ? 0.55 : 0.62;
        out.push(
          new TileLayer({
            id: `labels-${basemap}`,
            data: labelsUrl,
            minZoom: 0,
            maxZoom: 16,
            tileSize: 256,
            opacity: labelOpacity,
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
    const gratOpacity = Math.max(0, Math.min(1, (4.8 - viewState.zoom) / 1.8));
    if (gratOpacity > 0.02) {
      out.push(
        new PathLayer<{ path: [number, number][]; major?: boolean }>({
          id: "graticule-grid",
          data: GRATICULE_PATHS,
          opacity: gratOpacity,
          getPath: (d) => d.path,
          getColor: (d) =>
            basemap === "satellite"
              ? d.major ? [220, 227, 236, 75] : [220, 227, 236, 36]
              : d.major ? [72, 84, 102, 80] : [47, 57, 71, 48],
          widthMinPixels: 0.5,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }
    return out;
  }, [basemap, showLabelsOverlay, Math.floor(viewState.zoom * 2)]);

  const overlayVectorLayers = useMemo<LayersList>(() => {
    const out: LayersList = [];
    if (s2Enabled && s2Scene) {
      out.push(
        new BitmapLayer({
          id: `s2-${s2Scene.scene_id}`,
          image: `/api/imagery/${s2Scene.artifact_id}/image?t_k=${encodeURIComponent(effectiveTk)}`,
          bounds: s2Scene.bbox,
          opacity: s2Opacity,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }
    if (layers.airspace && airspaceFeatures.length > 0) {
      out.push(
        new GeoJsonLayer({
          id: "airspace-fir-fills",
          data: { type: "FeatureCollection", features: airspaceFeatures },
          filled: true,
          stroked: true,
          parameters: GROUND_OVERLAY_PARAMS,
          getFillColor: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            return p?.czib ? [...CLR_CRIMSON, 26] : [0, 0, 0, 0];
          },
          getLineColor: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            return p?.czib ? [...CLR_CRIMSON, 180] : [...CLR_STEEL, 65];
          },
          lineWidthMinPixels: 0.75,
          pickable: true,
          onHover: (info: PickingInfo<Feature>) => {
            const p = info.object?.properties as Record<string, unknown> | undefined;
            if (!p) {
              setHoverTooltip(null);
              return;
            }
            const firId = String(p.fir_id ?? "").toUpperCase();
            const czib = czibByFir.get(firId);
            if (czib) {
              const validUntil = String(czib.metadata?.valid_until ?? "—");
              setHoverTooltip({
                x: info.x,
                y: info.y,
                text: `${firId} · ${String(p.czib ?? "ADVISORY")}\n${czib.title}\nValid until: ${validUntil} · All altitudes/FL\nSource: ${String(czib.metadata?.source_label ?? "EASA CZIB")} · SHA ${czib.artifact_id.slice(0, 8)}`,
              });
            } else {
              setHoverTooltip({
                x: info.x,
                y: info.y,
                text: `${String(p.name ?? firId)}\nStatus: Open / No active CZIB stored (FAA NOTAM live key not configured)`,
              });
            }
          },
          onClick: (info: PickingInfo<Feature>) => {
            if (info.coordinate && info.coordinate.length >= 2) {
              onEmptyClick(info.coordinate[1], info.coordinate[0]);
            }
          },
        }),
        new PathLayer<{ path: [number, number][]; active: boolean }>({
          id: "airspace-czib-dashed",
          data: airspaceDashedPaths,
          getPath: (d) => d.path,
          getColor: [...CLR_CRIMSON, 235],
          widthMinPixels: 1.8,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
      if (airspaceLabels.length > 0) {
        out.push(
          new TextLayer<{ label: string; pos: [number, number]; active: boolean }>({
            id: "airspace-czib-labels",
            data: airspaceLabels,
            characterSet: "auto",
            getPosition: (d) => d.pos,
            getText: (d) => d.label,
            getSize: 9.5,
            getColor: [...CLR_BONE, 240],
            getBackgroundColor: [18, 12, 14, 228],
            background: true,
            backgroundPadding: [5, 2],
            fontFamily: "JetBrains Mono Variable, ui-monospace, monospace",
          })
        );
      }
    }
    if (infraVectorFeatures.length > 0) {
      out.push(
        new GeoJsonLayer({
          id: "infra-vectors",
          data: { type: "FeatureCollection", features: infraVectorFeatures },
          filled: true,
          stroked: true,
          parameters: GROUND_OVERLAY_PARAMS,
          getFillColor: (f) => {
            const lt = String((f.properties as Record<string, unknown> | null)?.layer_type ?? "");
            if (lt === "military_zone") return [...CLR_CRIMSON, 18];
            if (lt === "anchorage") return [...CLR_STEEL, 14];
            return [0, 0, 0, 0];
          },
          getLineColor: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const lt = String(p?.layer_type ?? "");
            const gid = String(p?.geom_id ?? "");
            if (hoveredGeomId !== null && gid === hoveredGeomId) return [...CLR_BONE, 235];
            if (lt === "military_zone") return [...CLR_CRIMSON, 130];
            if (lt === "submarine_cable") return [...CLR_STEEL, 72];
            return [...CLR_STEEL, 60];
          },
          lineWidthMinPixels: 0.7,
          updateTriggers: { getLineColor: [hoveredGeomId] },
          pickable: true,
          onHover: (info: PickingInfo<Feature>) => {
            const p = info.object?.properties as Record<string, unknown> | undefined;
            setHoveredGeomId(p ? String(p.geom_id ?? "") : null);
            setHoverTooltip(
              p ? { x: info.x, y: info.y, text: `${String(p.name ?? p.layer_type)}\n[${String(p.layer_type)}]` } : null
            );
          },
        })
      );
    }
    if (layers.aoiBox && !globalScope) {
      const aoi = aois.find((a) => a.aoi_id === selectedAoi);
      if (aoi) {
        const [minLon, minLat, maxLon, maxLat] = aoi.bbox;
        out.push(
          new GeoJsonLayer({
            id: "aoi-box",
            data: {
              type: "Feature",
              properties: {},
              geometry: {
                type: "Polygon",
                coordinates: [[[minLon, minLat], [maxLon, minLat], [maxLon, maxLat], [minLon, maxLat], [minLon, minLat]]],
              },
            },
            filled: false,
            stroked: true,
            getLineColor: [...CLR_STEEL, 110],
            lineWidthMinPixels: 0.85,
            parameters: GROUND_OVERLAY_PARAMS,
          })
        );
      }
    }
    if (filteredGpsJam.length > 0 && viewState.zoom >= 3.0) {
      out.push(
        new H3HexagonLayer<GpsJamCell>({
          id: "gpsjam-h3-layer",
          data: filteredGpsJam,
          getHexagon: (d) => d.h3_hex,
          extruded: false,
          filled: true,
          stroked: true,
          parameters: GROUND_OVERLAY_PARAMS,
          getFillColor: (d) => [...CLR_AMBER, Math.round(30 + d.score * 26)],
          getLineColor: [...CLR_AMBER, 68],
          lineWidthMinPixels: 0.5,
          pickable: true,
          onHover: (info: PickingInfo<GpsJamCell>) => {
            if (!info.object) {
              setHoverTooltip(null);
              return;
            }
            const g = info.object;
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `GPSJam ${g.h3_hex}\nInterference ${(g.score * 100).toFixed(1)}% (n_obs=${g.bad + g.good})`,
            });
          },
        })
      );
    }
    if (layers.weather && weather.length > 0 && viewState.zoom >= 5.5) {
      out.push(
        new IconLayer<WeatherPoint>({
          id: "weather-wind",
          data: weather,
          opacity: 0.55,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.windArrow,
          getAngle: (d) => -((d.wind_direction_10m_deg ?? 0) + 180),
          getSize: 14,
          sizeMinPixels: 10,
          sizeMaxPixels: 18,
        })
      );
    }
    return out;
  }, [
    s2Enabled,
    s2Scene,
    s2Opacity,
    effectiveTk,
    layers.airspace,
    layers.aoiBox,
    layers.weather,
    airspaceFeatures,
    airspaceDashedPaths,
    airspaceLabels,
    infraVectorFeatures,
    filteredGpsJam,
    weather,
    globalScope,
    aois,
    selectedAoi,
    hoveredGeomId,
    czibByFir,
    viewState.zoom >= 3.0,
    viewState.zoom >= 5.5,
    onEmptyClick,
    setHoverTooltip,
  ]);

  const arcLayers = useMemo<LayersList>(() => {
    if (displayedArcs.length === 0) return [];
    const hasSpotlight = Boolean(spotlight && spotlight.edges.length > 0);
    return [
      new ArcLayer<UnifiedMapEdge>({
        id: "unified-relation-arcs",
        data: displayedArcs,
        greatCircle: true,
        numSegments: 48,
        wrapLongitude: true,
        getSourcePosition: (d) => d.srcPos,
        getTargetPosition: (d) => d.dstPos,
        getSourceColor: (d) => {
          if (hasSpotlight && spotlight) {
            if (d.id === spotlight.primaryEdgeId && d.tier === "critical") return [...CLR_CRIMSON, 250];
            if (d.tier === "watch") return [...CLR_SAND, 230];
            return [...CLR_BONE, 225];
          }
          if (d.tier === "critical") return [...CLR_CRIMSON, 175];
          if (d.tier === "watch") return [...CLR_SAND, 115];
          return [...CLR_STEEL, 82];
        },
        getTargetColor: (d) => {
          if (hasSpotlight && spotlight) {
            if (d.id === spotlight.primaryEdgeId && d.tier === "critical") return [...CLR_CRIMSON, 225];
            return [...CLR_STEEL, 195];
          }
          if (d.tier === "critical") return [...CLR_CRIMSON, 130];
          return [...CLR_STEEL, 64];
        },
        getWidth: (d) => (hasSpotlight && d.id === spotlight?.primaryEdgeId ? 2.4 : d.tier === "critical" ? 1.5 : 1.05),
        // Flat-ish globe-hugging arcs (0.06–0.22 scaled by real distance)
        getHeight: (d) => Math.min(0.22, 0.06 + d.distKm / 18_000),
        updateTriggers: {
          getSourceColor: [activeFocusKey],
          getTargetColor: [activeFocusKey],
          getWidth: [activeFocusKey],
        },
        pickable: true,
        onClick: (info: PickingInfo<UnifiedMapEdge>) => {
          if (!info.object) return;
          setHoveredFocusKey(info.object.srcKey);
          setHoveredEdgeChain(`${info.object.srcLabel} → ${info.object.dstLabel} · ${info.object.relation}`);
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
            text: `${e.srcLabel} → ${e.dstLabel}\n${e.relation} · ${Math.round(e.distKm)} km`,
          });
        },
      }),
    ];
  }, [displayedArcs, spotlight, activeFocusKey, setHoverTooltip]);

  const staticSignalLayers = useMemo<LayersList>(() => {
    const out: LayersList = [];
    const hasSpotlight = Boolean(spotlight && spotlight.edges.length > 0);
    const dim = (keep: boolean) => (!hasSpotlight || keep ? 1.0 : 0.16);

    if (layers.sar && sarDetections.length > 0) {
      out.push(
        new IconLayer<SarDetection>({
          id: "sar-detections",
          data: sarDetections,
          opacity: dim(selection?.kind === "sar"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.sarTarget,
          getSize: 16,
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
            setHoverTooltip(
              info.object
                ? { x: info.x, y: info.y, text: `S-1 CFAR (Preview)\nsnr=${info.object.snr_db ?? "?"} dB` }
                : null
            );
          },
        })
      );
    }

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
          getSize: (d) => (MAJOR_NODE_NAMES.has(d.name) || linkedEntityIds.has(d.entity_id) ? 19 : 15),
          sizeMinPixels: 14,
          sizeMaxPixels: 24,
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
            setHoverTooltip({ x: info.x, y: info.y, text: `${info.object.name}\n${info.object.entity_type.toUpperCase()}` });
          },
        })
      );
      if (viewState.zoom >= 7.0) {
        const hasBasemapLabels = showLabelsOverlay && basemap !== "offline";
        const lbls = visibleEntities.filter((e) =>
          hasBasemapLabels
            ? e.entity_type === "chokepoint" || UNIQUE_OPERATIONAL_LABELS.has(e.name)
            : MAJOR_NODE_NAMES.has(e.name) || linkedEntityIds.has(e.entity_id)
        );
        if (lbls.length > 0) {
          out.push(
            new TextLayer<EntityItem>({
              id: "osm-labels",
              data: lbls,
              opacity: dim(selection?.kind === "entity"),
              characterSet: "auto",
              getPosition: (d) => [d.lon, d.lat],
              getText: (d) => shortNodeLabel(d.name),
              getSize: 9.5,
              getColor: [...CLR_BONE, 235],
              getBackgroundColor: [12, 15, 20, 230],
              background: true,
              backgroundPadding: [5, 2],
              getPixelOffset: [0, 18],
              fontFamily: "Inter Variable, system-ui, sans-serif",
            })
          );
        }
      }
    }

    if (visibleEvents.length > 0) {
      out.push(
        new IconLayer<EventItem>({
          id: "events-icons",
          data: visibleEvents,
          getPosition: (d) => [d.lon as number, d.lat as number],
          getIcon: (d) => getEventIcon(d.source_id, d.event_type),
          getColor: (d) => {
            const keep = spotlight ? spotlight.hitNodeKeys.has(`event:${d.id}`) : true;
            return [255, 255, 255, keep ? 225 : 22];
          },
          getSize: 16,
          sizeMinPixels: 12,
          sizeMaxPixels: 22,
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

    // 3-Tier Progressive Alert & Hotspot Severity Hierarchy
    if (layers.alertBeacons) {
      if (alertFilter === "all" && mildDots.length > 0) {
        out.push(
          new ScatterplotLayer<MildClusterDot>({
            id: "mild-alert-dots",
            data: mildDots,
            getPosition: (d) => d.pos,
            getRadius: (d) => (d.count > 1 ? 18_000 + Math.min(40_000, d.count * 4_500) : 10_000),
            radiusMinPixels: 3.5,
            radiusMaxPixels: 9,
            filled: true,
            stroked: true,
            getFillColor: (d) => [...CLR_STEEL, d.count > 1 ? 135 : 105],
            getLineColor: [...CLR_BONE, 110],
            lineWidthMinPixels: 0.6,
            pickable: true,
            onClick: (info: PickingInfo<MildClusterDot>) => {
              const d = info.object;
              if (!d) return;
              if (d.count > 1) {
                setViewState((v) => ({
                  ...v,
                  longitude: d.pos[0],
                  latitude: d.pos[1],
                  zoom: Math.min(v.maxZoom, v.zoom + 1.8),
                  transitionDuration: 700,
                  transitionInterpolator: new FlyToInterpolator({ speed: 1.3 }),
                }));
              } else if (d.item && d.itemKind === "alert") {
                onFocusAlert(d.item as FusionAlert);
              } else if (d.item && d.itemKind === "hotspot") {
                setFocusedAlert(null);
                setSelection({ kind: "hotspot", data: d.item as HotspotItem }, false);
              }
            },
            onHover: (info: PickingInfo<MildClusterDot>) => {
              const d = info.object;
              setHoverTooltip(
                d
                  ? {
                      x: info.x,
                      y: info.y,
                      text:
                        d.count > 1
                          ? `${d.count} mild notices (click to zoom)\nSample: ${d.sampleTitle}`
                          : `[L1 / Minor] ${d.sampleTitle}`,
                    }
                  : null
              );
            },
          })
        );
      }

      if ((alertFilter === "elevated" || alertFilter === "all") && elevatedAlerts.length > 0) {
        out.push(
          new ScatterplotLayer<FusionAlert | HotspotItem>({
            id: "elevated-alert-rings",
            data: elevatedAlerts,
            getPosition: (d) => [d.lon as number, d.lat as number],
            getRadius: 24_000,
            radiusMinPixels: 5,
            radiusMaxPixels: 9,
            filled: true,
            stroked: true,
            getFillColor: [...CLR_AMBER, 48],
            getLineColor: [...CLR_AMBER, 200],
            lineWidthMinPixels: 1.1,
            pickable: true,
            onClick: (info: PickingInfo<FusionAlert | HotspotItem>) => {
              const obj = info.object;
              if (!obj) return;
              if ("alert_type" in obj) onFocusAlert(obj);
              else {
                setFocusedAlert(null);
                setSelection({ kind: "hotspot", data: obj }, false);
              }
            },
            onHover: (info: PickingInfo<FusionAlert | HotspotItem>) => {
              const obj = info.object;
              if (!obj) {
                setHoveredFocusKey(null);
                setHoverTooltip(null);
                return;
              }
              const isAlert = "alert_type" in obj;
              setHoveredFocusKey(isAlert ? `alert:${obj.id}` : `hotspot:${obj.hotspot_id}`);
              setHoverTooltip({
                x: info.x,
                y: info.y,
                text: isAlert
                  ? `[${obj.severity.toUpperCase()} · ${Math.round(obj.score)}] ${obj.title}`
                  : `[${obj.level}] ${obj.name} · Score ${Math.round(obj.score)}`,
              });
            },
          })
        );
      }

      if (criticalAlerts.length > 0) {
        out.push(
          new IconLayer<FusionAlert | HotspotItem>({
            id: "critical-alert-reticles",
            data: criticalAlerts,
            getPosition: (d) => [d.lon as number, d.lat as number],
            getIcon: () => ICONS.reticleCritical,
            getSize: 28,
            sizeMinPixels: 20,
            sizeMaxPixels: 34,
            pickable: true,
            onClick: (info: PickingInfo<FusionAlert | HotspotItem>) => {
              const obj = info.object;
              if (!obj) return;
              if ("alert_type" in obj) onFocusAlert(obj);
              else {
                setFocusedAlert(null);
                setSelection({ kind: "hotspot", data: obj }, false);
              }
            },
            onHover: (info: PickingInfo<FusionAlert | HotspotItem>) => {
              const obj = info.object;
              if (!obj) {
                setHoveredFocusKey(null);
                setHoverTooltip(null);
                return;
              }
              const isAlert = "alert_type" in obj;
              setHoveredFocusKey(isAlert ? `alert:${obj.id}` : `hotspot:${obj.hotspot_id}`);
              setHoverTooltip({
                x: info.x,
                y: info.y,
                text: isAlert
                  ? `[CRITICAL · ${Math.round(obj.score)}] ${obj.title}`
                  : `[${obj.level}] ${obj.name} · Score ${Math.round(obj.score)}`,
              });
            },
          })
        );
      }
    }

    return out;
  }, [
    layers.sar,
    layers.alertBeacons,
    alertFilter,
    sarDetections,
    visibleEntities,
    visibleEvents,
    mildDots,
    elevatedAlerts,
    criticalAlerts,
    linkedEntityIds,
    spotlight,
    activeFocusKey,
    showLabelsOverlay,
    basemap,
    selection,
    viewState.zoom >= 7.0,
    setSelection,
    setFocusedAlert,
    setHoverTooltip,
    setViewState,
    onFocusAlert,
  ]);

  // Moving tracks layer (rebuilds cleanly on 1s orbitTickMs without touching basemap!)
  const movingLayers = useMemo<LayersList>(() => {
    const out: LayersList = [];
    const selectedTrackId = selection?.kind === "track" ? selection.data.track_id : null;
    const selectedIcao = selection?.kind === "adsb" ? selection.data.icao24 : null;
    const trackDrMap = new Map<string, DeadReckonResult>();
    const tracksToDraw: TrackItem[] = [];
    const trailSegs: { trackId: string; path: [number, number][] }[] = [];

    if (snapshot) {
      for (const tr of snapshot.tracks) {
        const isOfac = tr.kind === "vessel" && sanctionedMmsiSet.has(tr.track_id);
        const isEmergency = tr.kind === "aircraft" && Boolean(tr.squawk && EMERGENCY_SQUAWKS.has(tr.squawk));
        const isLinked = tr.kind === "vessel" && linkedVesselIds.has(tr.track_id);
        const isSelected = tr.track_id === selectedTrackId;
        const enabled = tr.kind === "aircraft" ? layers.opensky : layers.ais;
        if (!enabled && !(isOfac || isEmergency || isLinked || isSelected)) continue;

        const spdMs = tr.kind === "aircraft" ? tr.velocity : tr.velocity * KTS_TO_MS;
        const maxSec = tr.kind === "aircraft" ? MAX_AIR_EXTRAP_SEC : MAX_SEA_EXTRAP_SEC;
        const dr = deadReckon(tr.lat, tr.lon, tr.heading_deg, spdMs, tr.event_time, motionRefMs, maxSec);
        trackDrMap.set(`${tr.kind}:${tr.track_id}`, dr);
        tracksToDraw.push(dr.isExtrapolated ? { ...tr, lat: dr.lat, lon: dr.lon } : tr);

        if ((layers.trails || isSelected) && tr.trail.length >= 2) {
          const pts: [number, number][] = dr.isExtrapolated ? [...tr.trail, [dr.lon, dr.lat]] : tr.trail;
          for (const seg of sanitizeTrail(pts)) {
            trailSegs.push({ trackId: tr.track_id, path: seg });
          }
        }
      }
    }

    if (trailSegs.length > 0) {
      out.push(
        new PathLayer<{ trackId: string; path: [number, number][] }>({
          id: "track-trails",
          data: trailSegs,
          getPath: (d) => d.path,
          getColor: (d) => (sanctionedMmsiSet.has(d.trackId) ? [...CLR_CRIMSON, 185] : [...CLR_STEEL, 80]),
          widthMinPixels: 0.9,
        })
      );
    }

    if (tracksToDraw.length > 0) {
      out.push(
        new IconLayer<TrackItem>({
          id: "track-icons",
          data: tracksToDraw,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => {
            if (d.kind === "vessel") {
              return sanctionedMmsiSet.has(d.track_id) ? ICONS.vesselSanctioned : ICONS.vessel;
            }
            return d.squawk && EMERGENCY_SQUAWKS.has(d.squawk) ? ICONS.aircraftAlert : ICONS.aircraftCivil;
          },
          getAngle: (d) => -d.heading_deg,
          getSize: (d) => (sanctionedMmsiSet.has(d.track_id) ? 26 : d.kind === "vessel" ? 18 : 22),
          sizeMinPixels: 16,
          sizeMaxPixels: 32,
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
            setHoveredFocusKey(`${t.kind}:${t.track_id}`);
            const dr = trackDrMap.get(`${t.kind}:${t.track_id}`);
            const tag = sanctionedMmsiSet.has(t.track_id) ? "[OFAC SDN] " : "";
            const spd =
              t.kind === "aircraft" ? `${Math.round(t.velocity * 1.94384)} kt` : `${t.velocity.toFixed(1)} kn`;
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${tag}${t.label} (${t.track_id})\n${t.kind === "aircraft" ? formatFlightLevel(t.altitude_m) : "AIS"} · ${spd}\n${formatAgeLabel(dr)}`,
            });
          },
        })
      );
    }

    const adsbDrMap = new Map<string, DeadReckonResult>();
    const adsbToDraw: AdsbAircraft[] = [];
    for (const a of mergedAdsbSource) {
      const isEmergency = Boolean(a.squawk && EMERGENCY_SQUAWKS.has(a.squawk));
      const isTanker = isTankerOrIsr(a.aircraft_type);
      const isSelected = a.icao24 === selectedIcao;
      const show =
        isEmergency ||
        isSelected ||
        (layers.adsbMil && (isTanker || (a.is_military && viewState.zoom >= 4.0))) ||
        layers.opensky;
      if (!show) continue;
      const spdMs = a.gs_kn !== null ? a.gs_kn * KTS_TO_MS : 0;
      const dr = deadReckon(a.lat, a.lon, a.track_deg, spdMs, a.event_time, motionRefMs, MAX_AIR_EXTRAP_SEC);
      adsbDrMap.set(a.icao24, dr);
      adsbToDraw.push(dr.isExtrapolated ? { ...a, lat: dr.lat, lon: dr.lon } : a);
    }

    if (adsbToDraw.length > 0) {
      out.push(
        new IconLayer<AdsbAircraft>({
          id: "adsb-mil-layer",
          data: adsbToDraw,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => {
            if (d.squawk && EMERGENCY_SQUAWKS.has(d.squawk)) return ICONS.aircraftAlert;
            if (isTankerOrIsr(d.aircraft_type)) return ICONS.aircraftTanker;
            return d.is_military ? ICONS.aircraftMil : ICONS.aircraftCivil;
          },
          getAngle: (d) => -(d.track_deg ?? 0),
          getSize: (d) => (isTankerOrIsr(d.aircraft_type) ? 22 : d.is_military ? 20 : 18),
          sizeMinPixels: 15,
          sizeMaxPixels: 28,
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
              text: `${tag}${a.callsign ?? a.icao24} (${a.aircraft_type ?? "?"})\n${a.alt_baro_ft ?? "?"} ft · NACp ${a.nac_p ?? "?"}\n${formatAgeLabel(dr)}`,
            });
          },
        })
      );
    }

    // Live 1s SGP4 satellites (clean dashed tracks, no permanent cluttered text boxes!)
    if (layers.orbits && liveOrbits.length > 0) {
      const orbitSegs = liveOrbits.flatMap((s) =>
        s.ground_track_segments.flatMap((rawSeg) =>
          toDashedSegments(rawSeg, 2, 1).map((seg) => ({ seg }))
        )
      );
      out.push(
        new PathLayer<{ seg: [number, number][] }>({
          id: "orbit-tracks",
          data: orbitSegs,
          getPath: (d) => d.seg,
          getColor: [...CLR_BONE, 58],
          widthMinPixels: 0.65,
        }),
        new ScatterplotLayer<OrbitSat>({
          id: "orbit-footprints",
          data: liveOrbits,
          getPosition: (d) => [d.lon, d.lat],
          getRadius: (d) => d.footprint_radius_m,
          filled: true,
          stroked: true,
          getFillColor: [...CLR_BONE, 8],
          getLineColor: [...CLR_STEEL, 64],
          lineWidthMinPixels: 0.6,
        }),
        new IconLayer<OrbitSat>({
          id: "orbit-sats",
          data: liveOrbits,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => getSatelliteIcon(d.name, d.constellation),
          getSize: 24,
          sizeMinPixels: 20,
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
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${s.name} (NORAD ${s.norad_id})\nSGP4 live · alt ${s.alt_km} km · v ${s.vel_kms} km/s`,
            });
          },
        })
      );
    }

    return out;
  }, [
    snapshot,
    mergedAdsbSource,
    liveOrbits,
    layers.opensky,
    layers.ais,
    layers.adsbMil,
    layers.trails,
    layers.orbits,
    sanctionedMmsiSet,
    linkedVesselIds,
    selection,
    motionRefMs,
    viewState.zoom >= 4.0,
    setSelection,
    setFocusedAlert,
    setHoverTooltip,
  ]);

  const spotlightLayers = useMemo<LayersList>(() => {
    const out: LayersList = [];
    if (spotlight && spotlight.badges.length > 0 && spotlight.edges.length > 0) {
      out.push(
        new ScatterplotLayer<FocusNodeBadge>({
          id: "spotlight-endpoint-rings",
          data: spotlight.badges,
          getPosition: (d) => d.pos,
          getRadius: (d) => (d.key === spotlight.activeFocusKey ? 18_000 : 10_000),
          radiusMinPixels: 5,
          radiusMaxPixels: 15,
          filled: false,
          stroked: true,
          getLineColor: (d) =>
            d.key === spotlight.activeFocusKey
              ? [...CLR_BONE, 245]
              : d.tier === "critical"
                ? [...CLR_CRIMSON, 235]
                : [...CLR_SAND, 215],
          lineWidthMinPixels: 1.3,
        }),
        new TextLayer<FocusNodeBadge>({
          id: "spotlight-leader-stems",
          data: spotlight.badges.slice(0, 8),
          characterSet: ["│"],
          getPosition: (d) => d.pos,
          getText: () => "│",
          getSize: 11,
          getColor: (d) => (d.tier === "critical" ? [...CLR_CRIMSON, 215] : [...CLR_STEEL, 195]),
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
          getBackgroundColor: [12, 15, 20, 236],
          background: true,
          backgroundPadding: [5, 2.5],
          getPixelOffset: [0, -28],
          fontFamily: "Inter Variable, system-ui, sans-serif",
        })
      );
    }
    if (focusedAlert && focusedAlert.lat !== null && focusedAlert.lon !== null) {
      out.push(
        new ScatterplotLayer<FusionAlert>({
          id: "focused-alert-halo",
          data: [focusedAlert],
          getPosition: (d) => [d.lon as number, d.lat as number],
          getRadius: 36_000,
          radiusMinPixels: 18,
          radiusMaxPixels: 42,
          filled: false,
          stroked: true,
          getLineColor: [...CLR_BONE, 235],
          lineWidthMinPixels: 1.2,
        })
      );
    }
    return out;
  }, [spotlight, focusedAlert]);

  const deckLayers = useMemo<LayersList>(
    () => [
      ...basemapLayers,
      ...overlayVectorLayers,
      ...arcLayers,
      ...staticSignalLayers,
      ...movingLayers,
      ...spotlightLayers,
    ],
    [basemapLayers, overlayVectorLayers, arcLayers, staticSignalLayers, movingLayers, spotlightLayers]
  );

  const floatingChain = hoveredEdgeChain ?? spotlight?.chainLabel ?? null;

  return (
    <>
      <div className="globe-atmosphere" aria-hidden="true" />

      <div className="globe-layer-host">
        <DeckGL
          views={globeView}
          viewState={viewState as never}
          useDevicePixels={Math.min(window.devicePixelRatio || 1, 2)}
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
          controller={{
            inertia: 350,
            scrollZoom: { smooth: true, speed: 0.012 },
          }}
          layers={deckLayers}
          onClick={(info) => {
            if (!info.object && info.coordinate && info.coordinate.length >= 2) {
              onEmptyClick(info.coordinate[1], info.coordinate[0]);
            }
          }}
        />
      </div>

      {/* Whisper-quiet Theater switcher */}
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
              setViewState({
                ...p.view,
                transitionDuration: 950,
                transitionInterpolator: new FlyToInterpolator({ speed: 1.3 }),
              });
            }}
          >
            {!activePresetId && <option value="">Custom View</option>}
            {CAMERA_PRESETS.map((p) => (
              <option key={p.id} value={p.id}>
                {p.label}
              </option>
            ))}
          </select>
          <ChevronDown size={11} strokeWidth={1.25} className="theater-select-icon" />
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
                  ? "#C9B38C"
                  : "#DCE3EC",
            }}
          />
          <span>{floatingChain}</span>
        </div>
      )}

      {/* Smooth Zoom Camera Controls */}
      <div className="cam-stack">
        <button
          type="button"
          className="cam-btn"
          aria-label="Zoom in"
          onClick={() => {
            setActivePresetId(null);
            setViewState((v) => ({
              ...v,
              zoom: Math.min(v.maxZoom, v.zoom + 0.8),
              transitionDuration: 320,
              transitionInterpolator: new LinearInterpolator(["zoom"]),
            }));
          }}
        >
          <Plus size={13} strokeWidth={1.25} />
        </button>
        <button
          type="button"
          className="cam-btn"
          aria-label="Zoom out"
          onClick={() => {
            setActivePresetId(null);
            setViewState((v) => ({
              ...v,
              zoom: Math.max(v.minZoom, v.zoom - 0.8),
              transitionDuration: 320,
              transitionInterpolator: new LinearInterpolator(["zoom"]),
            }));
          }}
        >
          <Minus size={13} strokeWidth={1.25} />
        </button>
        <button
          type="button"
          className="cam-btn"
          aria-label="Reset camera"
          title="Reset camera"
          onClick={resetCamera}
        >
          <Crosshair size={12} strokeWidth={1.25} />
        </button>
      </div>
    </>
  );
}
