import { useEffect, useMemo, useRef, useState } from "react";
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
  propagateSatellitesPositionFast,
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

// Continuous seamless retina basemap across ALL zoom levels (0–16)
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
const CLR_CRIMSON: [number, number, number] = [209, 61, 69];
const CLR_SAND: [number, number, number] = [201, 179, 140];
const CLR_STEEL: [number, number, number] = [142, 162, 184];
const CLR_BONE: [number, number, number] = [220, 227, 236];

// Single clean ScatterplotLayer polar cap discs covering EPSG:3857 ±85.05° holes (zero triangulation rings!)
const POLAR_CAPS: { pos: [number, number] }[] = [
  { pos: [0, 90] },
  { pos: [0, -90] },
];

/** Split a polyline into crisp alternating dashed segments (WebGL-safe). */
function toDashedSegments(pts: [number, number][], dashPts = 2, gapPts = 1): [number, number][][] {
  const out: [number, number][][] = [];
  const step = Math.max(2, dashPts + gapPts);
  for (let i = 0; i + 1 < pts.length; i += step) {
    const end = Math.min(pts.length, i + dashPts);
    if (end - i >= 2) out.push(pts.slice(i, end));
  }
  return out;
}

/** Sanitize track trail: keep short tail (last 10 points) & split whenever jump > 35 km. */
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

// Unique operational labels that don't duplicate basemap city names (Algeciras, Ceuta, Tetouan, Asilah, Tangier, etc.)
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

function isNoisyClusterRelation(rel: string): boolean {
  const r = rel.toLowerCase();
  return r === "same_incident_cluster" || r === "same_story_cluster";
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
  const [frameClockMs, setFrameClockMs] = useState(() => Date.now());
  const lastStoreClockRef = useRef(0);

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

  // Silky 30fps requestAnimationFrame motion loop (zero 1s jumping!)
  // Store `liveClockMs` only updates every 1s so Inspector/Dossier never churn 30×/sec.
  useEffect(() => {
    let rafId = 0;
    let lastFrame = 0;
    const loop = (now: number) => {
      if (now - lastFrame >= 33) {
        lastFrame = now;
        const ts = Date.now();
        setFrameClockMs(ts);
        if (ts - lastStoreClockRef.current >= 1000) {
          lastStoreClockRef.current = ts;
          setLiveClockMs(ts);
        }
      }
      rafId = window.requestAnimationFrame(loop);
    };
    rafId = window.requestAnimationFrame(loop);
    return () => window.cancelAnimationFrame(rafId);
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
      (Math.abs(frameClockMs - tvMs) < 900_000 || Math.abs(maxEvMs - tvMs) < 300_000)
    );
  }, [lockTk, playing, livePush, tV, health?.data_bounds.max_event_time, frameClockMs]);

  const motionRefMs = useMemo(() => {
    if (isLiveClockMode) return frameClockMs;
    const tvMs = new Date(tV).getTime();
    return Number.isNaN(tvMs) ? frameClockMs : tvMs;
  }, [isLiveClockMode, frameClockMs, tV]);

  // Recompute ±45m dashed ground tracks every 10s, propagate exact sat positions every frame
  const trackBucket10s = Math.floor(motionRefMs / 10_000);
  const orbitsWithTracks = useMemo(
    () => propagateSatellitesSgp4(orbits, trackBucket10s * 10_000, 45, 90),
    [orbits, trackBucket10s]
  );
  const liveOrbits = useMemo(
    () => propagateSatellitesPositionFast(orbitsWithTracks, motionRefMs),
    [orbitsWithTracks, motionRefMs]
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

  // Unified real geo-located relationship arcs from /api/graph, /api/conclusions & /api/snapshot
  // Built BEFORE entity/event/track filtering so signal-only mode always shows every linked endpoint!
  const { unifiedEdges, nodeLabelByKey, nodePosByKey, linkedEntityIds, linkedEventIds, linkedVesselIds } = useMemo(() => {
    const edges: UnifiedMapEdge[] = [];
    const seen = new Set<string>();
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
      if (haversineKm(e.srcPos[1], e.srcPos[0], e.dstPos[1], e.dstPos[0]) < 0.2) return;
      const pairKey = [e.srcKey, e.dstKey].sort().join("|") + "|" + e.relation;
      if (seen.has(pairKey)) return;
      seen.add(pairKey);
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
        // Hide noisy event-to-event cluster streaks unless user explicitly toggles Event Arcs ON
        if (!layers.eventArcs && isNoisyClusterRelation(ge.relation)) continue;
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

    return {
      unifiedEdges: edges,
      nodeLabelByKey: labelMap,
      nodePosByKey: posMap,
      linkedEntityIds: entIds,
      linkedEventIds: evIds,
      linkedVesselIds: vslIds,
    };
  }, [graphData, hotspots, conclusions, snapshot, vectors, layers.infraArcs, layers.eventArcs]);

  const visibleEvents = useMemo(() => {
    if (!snapshot) return [];
    const wideZoom = viewState.zoom < 3.2;
    const selectedEventId = selection?.kind === "event" ? selection.data.id : null;
    return snapshot.events.filter((e) => {
      if (e.lat === null || e.lon === null) return false;
      // Always show selected or arc-connected events even in signal-only mode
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
    const selectedEntityId = selection?.kind === "entity" ? selection.data.entity_id : null;
    return snapshot.entities.filter((e) => {
      // Always show selected or arc-connected sites/ports/chokepoints in signal-only mode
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

  // Smooth continuous dead-reckoning — signal-only by default (OFAC / emergency / linked / selected)
  const { animatedTracks, trackDrMap, sanitizedTrailSegments } = useMemo(() => {
    const map = new Map<string, DeadReckonResult>();
    const trailSegs: { trackId: string; kind: "aircraft" | "vessel"; path: [number, number][] }[] = [];
    if (!snapshot) {
      return { animatedTracks: [] as TrackItem[], trackDrMap: map, sanitizedTrailSegments: trailSegs };
    }
    const selectedTrackId = selection?.kind === "track" ? selection.data.track_id : null;
    const out: TrackItem[] = [];
    for (const tr of snapshot.tracks) {
      const isOfac = tr.kind === "vessel" && sanctionedMmsiSet.has(tr.track_id);
      const isEmergency = tr.kind === "aircraft" && Boolean(tr.squawk && EMERGENCY_SQUAWKS.has(tr.squawk));
      const isLinked = tr.kind === "vessel" && linkedVesselIds.has(tr.track_id);
      const isSelected = tr.track_id === selectedTrackId;
      const isInteresting = isOfac || isEmergency || isLinked || isSelected;
      const layerEnabled = tr.kind === "aircraft" ? layers.opensky : layers.ais;
      if (!layerEnabled && !isInteresting) continue;

      const spdMs = tr.kind === "aircraft" ? tr.velocity : tr.velocity * KTS_TO_MS;
      const maxSec = tr.kind === "aircraft" ? MAX_AIR_EXTRAP_SEC : MAX_SEA_EXTRAP_SEC;
      const dr = deadReckon(tr.lat, tr.lon, tr.heading_deg, spdMs, tr.event_time, motionRefMs, maxSec);
      map.set(`${tr.kind}:${tr.track_id}`, dr);
      const nextTrack = dr.isExtrapolated ? { ...tr, lat: dr.lat, lon: dr.lon } : tr;
      out.push(nextTrack);

      // Only draw short sanitized tails when explicitly toggled ON, or for the selected/OFAC/emergency asset
      if ((layers.trails || isSelected || isOfac || isEmergency) && tr.trail.length >= 2) {
        const pts: [number, number][] = dr.isExtrapolated
          ? [...tr.trail, [dr.lon, dr.lat]]
          : tr.trail;
        for (const seg of sanitizeTrail(pts)) {
          trailSegs.push({ trackId: tr.track_id, kind: tr.kind, path: seg });
        }
      }
    }
    return { animatedTracks: out, trackDrMap: map, sanitizedTrailSegments: trailSegs };
  }, [snapshot, layers.opensky, layers.ais, layers.trails, motionRefMs, sanctionedMmsiSet, linkedVesselIds, selection]);

  // Merge worldwide on-zoom `/api/live/viewport` aircraft with global `extraLayers.adsb_aircraft`
  const mergedAdsbSource = useMemo(() => {
    const byHex = new Map<string, AdsbAircraft>();
    if (extraLayers) {
      for (const a of extraLayers.adsb_aircraft) {
        byHex.set(a.icao24, a);
      }
    }
    for (const a of viewportAircraft) {
      byHex.set(a.icao24, a);
    }
    return Array.from(byHex.values());
  }, [extraLayers, viewportAircraft]);

  // Signal-only ADS-B by default: show emergency squawks, tanker/ISR loiters, or selected aircraft;
  // routine civil ADS-B only when user toggles OpenSky / Civil Air ON.
  const { animatedAdsb, adsbDrMap } = useMemo(() => {
    const map = new Map<string, DeadReckonResult>();
    if (mergedAdsbSource.length === 0) {
      return { animatedAdsb: [] as AdsbAircraft[], adsbDrMap: map };
    }
    const selectedIcao = selection?.kind === "adsb" ? selection.data.icao24 : null;
    const out: AdsbAircraft[] = [];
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
  }, [mergedAdsbSource, layers.adsbMil, layers.opensky, motionRefMs, selection, viewState.zoom]);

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
      const rootLabel =
        nodeLabelByKey.get(activeFocusKey) ?? activeFocusKey.split(":").slice(1).join(":");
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

    // 1. Unified Seamless Basemap across ALL zoom levels (zero style jump, zero North Pole rings!)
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
        // Single clean polar cap discs (zero triangulation artifacts over ±85.05°)
        new ScatterplotLayer<{ pos: [number, number] }>({
          id: "polar-cap-discs",
          data: POLAR_CAPS,
          getPosition: (d) => d.pos,
          getRadius: 565_000,
          filled: true,
          stroked: false,
          getFillColor: basemap === "satellite" ? [15, 22, 30, 255] : [11, 14, 19, 255],
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );

      // Smooth fade-in of labels as the user zooms in
      const labelOpacity =
        basemap === "satellite"
          ? 0.42
          : Math.max(0, Math.min(0.68, (viewState.zoom - 2.6) * 0.25));
      if (showLabelsOverlay && (basemap === "satellite" || viewState.zoom >= 2.8)) {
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

    // Subtle 15°–30° hairline graticule, completely off at regional zoom (z >= 5)
    const gratOpacity = Math.max(0, Math.min(1, (5.0 - viewState.zoom) / 1.8));
    if (gratOpacity > 0.02) {
      out.push(
        new PathLayer<{ path: [number, number][]; major?: boolean }>({
          id: "graticule-grid",
          data: GRATICULE_PATHS,
          opacity: gratOpacity,
          getPath: (d) => d.path,
          getColor: (d) => (d.major ? [72, 84, 102, 85] : [47, 57, 71, 52]),
          widthMinPixels: 0.5,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }

    // 2. Sentinel-2 L2A AOI Overlay (off by default — user toggles in Layers)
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

    // 3. Geodesic Airspace Outlines & Reference Infrastructure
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
            if (lt === "anchorage") return [...CLR_STEEL, Math.round(12 * dim(false))];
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
                return [...CLR_BONE, Math.round(165 * dim(false))];
              }
              return [...CLR_STEEL, Math.round(44 * dim(false))];
            }
            if (lt === "pipeline" || lt === "power_line") {
              return hov ? [...CLR_BONE, 210] : [...CLR_STEEL, Math.round(64 * dim(false))];
            }
            if (lt === "military_zone") {
              if (p?.kind === "airspace_fir") {
                return p?.fir_id === "MUFH"
                  ? [...CLR_CRIMSON, Math.round(190 * dim(false))]
                  : [...CLR_STEEL, Math.round(58 * dim(false))];
              }
              return [...CLR_CRIMSON, Math.round(125 * dim(false))];
            }
            return [...CLR_STEEL, Math.round(55 * dim(false))];
          },
          getLineWidth: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const gid = String(p?.geom_id ?? "");
            const nm = String(p?.name ?? "");
            if (hoveredGeomId !== null && gid === hoveredGeomId) return 2.0;
            if (p?.kind === "airspace_fir") return p?.fir_id === "MUFH" ? 1.3 : 0.7;
            if (inCubaTheater && isFeaturedCubaCable(gid, nm)) return 1.4;
            return String(p?.layer_type ?? "") === "submarine_cable" ? 0.65 : 0.85;
          },
          lineWidthUnits: "pixels",
          lineWidthMinPixels: 0.6,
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
            getBackgroundColor: [12, 15, 20, 224],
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
          getLineColor: [...CLR_STEEL, 100],
          lineWidthMinPixels: 0.85,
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
          getFillColor: (d) => [...CLR_STEEL, Math.min(64, 12 + d.count * 8)],
          getLineColor: [...CLR_STEEL, 80],
          lineWidthMinPixels: 0.6,
          extruded: false,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }

    // 6. Softened GPSJam H3 r4 Interference (subtle translucent champagne-sand so labels stay crisp)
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
            const alpha = Math.min(52, Math.round(18 + d.score * 34));
            return [...CLR_SAND, keep ? alpha : Math.round(alpha * 0.16)];
          },
          getLineColor: (d) => {
            const keep = spotlight ? spotlight.hitNodeKeys.has(`gpsjam:${d.h3_hex}`) : true;
            return [...CLR_SAND, keep ? 72 : 14];
          },
          lineWidthMinPixels: 0.6,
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

    // 7. Coarse Geo Rings
    if (layers.uncertaintyRings && coarseEvents.length > 0) {
      out.push(
        new ScatterplotLayer<EventItem>({
          id: "coarse-rings",
          data: coarseEvents,
          getPosition: (d) => [d.lon as number, d.lat as number],
          getRadius: (d) => Math.min(d.geo_radius_m ?? 75_000, 120_000),
          filled: false,
          stroked: true,
          getLineColor: [...CLR_SAND, 85],
          lineWidthMinPixels: 0.8,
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
          opacity: dim(false) * 0.5,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.windArrow,
          getAngle: (d) => -((d.wind_direction_10m_deg ?? 0) + 180),
          getSize: (d) => 12 + Math.min(8, (d.wind_speed_10m_ms ?? 0) * 0.8),
          sizeMinPixels: 10,
          sizeMaxPixels: 18,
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

    // 9. Visible Meaningful Geodesic Relationship Arcs
    // At rest: restrained bone/cool-steel hairline arcs (~0.38–0.5 opacity); crimson on critical/selected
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
              if (!spotlight.hitEdgeIds.has(d.id)) return [...CLR_STEEL, 14];
              if (d.id === spotlight.primaryEdgeId && d.tier === "critical") return [201, 59, 67, 250];
              if (d.tier === "watch") return [219, 192, 138, 240];
              return [...CLR_BONE, 235];
            }
            if (d.tier === "critical") return [201, 59, 67, 175];
            if (d.tier === "watch") return [...CLR_SAND, 148];
            return [...CLR_BONE, 118];
          },
          getTargetColor: (d) => {
            if (spotlight) {
              if (!spotlight.hitEdgeIds.has(d.id)) return [...CLR_STEEL, 10];
              if (d.id === spotlight.primaryEdgeId && d.tier === "critical") return [201, 59, 67, 230];
              if (d.tier === "watch") return [...CLR_SAND, 210];
              return [...CLR_STEEL, 210];
            }
            if (d.tier === "critical") return [201, 59, 67, 135];
            if (d.tier === "watch") return [...CLR_SAND, 115];
            return [...CLR_STEEL, 92];
          },
          getWidth: (d) => {
            if (spotlight) {
              if (!spotlight.hitEdgeIds.has(d.id)) return 0.45;
              if (d.id === spotlight.primaryEdgeId) return 2.5;
              return 1.6;
            }
            if (d.tier === "critical") return 1.65;
            if (d.tier === "watch") return 1.35;
            return 1.15;
          },
          getHeight: (d) => (spotlight?.hitEdgeIds.has(d.id) ? 0.28 : 0.22),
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

    // 10. Real-Time 30fps SGP4 Satellites + Delicate Dashed Ground Tracks
    if (layers.orbits && liveOrbits.length > 0) {
      const orbitSegs = orbitsWithTracks.flatMap((s) =>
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
          getColor: [...CLR_BONE, 72],
          widthMinPixels: viewState.zoom < 4.5 ? 0.8 : 0.65,
        }),
        new ScatterplotLayer<OrbitSat>({
          id: "orbit-footprints",
          data: liveOrbits,
          opacity: dim(selection?.kind === "orbit"),
          getPosition: (d) => [d.lon, d.lat],
          getRadius: (d) => d.footprint_radius_m,
          filled: true,
          stroked: true,
          getFillColor: [...CLR_BONE, 8],
          getLineColor: [...CLR_STEEL, 76],
          lineWidthMinPixels: 0.65,
        }),
        new IconLayer<OrbitSat>({
          id: "orbit-sats",
          data: liveOrbits,
          opacity: dim(selection?.kind === "orbit"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => getSatelliteIcon(d.name, d.constellation),
          getSize: 22,
          sizeMinPixels: 17,
          sizeMaxPixels: 26,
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
          getBackgroundColor: [12, 15, 20, 224],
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
          getSize: 16,
          sizeMinPixels: 11,
          sizeMaxPixels: 20,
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
            return [255, 255, 255, keep ? 235 : 26];
          },
          getSize: (d) => (MAJOR_NODE_NAMES.has(d.name) || linkedEntityIds.has(d.entity_id) ? 18 : 14),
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
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${info.object.name}\n${info.object.entity_type.toUpperCase()}`,
            });
          },
        })
      );
      // Deduplicate labels against basemap: only render unique operational labels when basemap labels are ON
      if (viewState.zoom >= 7.0) {
        const hasBasemapLabels = showLabelsOverlay && basemap !== "offline";
        const lbls = visibleEntities.filter((e) => {
          if (hasBasemapLabels) {
            return e.entity_type === "chokepoint" || UNIQUE_OPERATIONAL_LABELS.has(e.name);
          }
          return MAJOR_NODE_NAMES.has(e.name) || linkedEntityIds.has(e.entity_id);
        });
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
              getBackgroundColor: [12, 15, 20, 232],
              background: true,
              backgroundPadding: [5, 2],
              getPixelOffset: [0, 18],
              fontFamily: "Inter Variable, system-ui, sans-serif",
            })
          );
        }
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
            radiusMaxPixels: 30,
            filled: true,
            stroked: true,
            getFillColor: (d) => [...CLR_SAND, Math.round(ageAlpha(d.event_time) * 0.08)],
            getLineColor: (d) => [...CLR_SAND, ageAlpha(d.event_time)],
            lineWidthMinPixels: 0.75,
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
            return [255, 255, 255, keep ? ageAlpha(d.event_time) : 20];
          },
          getSize: (d) =>
            d.source_id === "usgs_eq" || d.source_id === "ign_eq" ? 18 : 13,
          sizeMinPixels: 10,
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

    // 14. Clean Sanitized Trails + Smooth 30fps Live Tracks
    if (animatedTracks.length > 0) {
      if (sanitizedTrailSegments.length > 0) {
        out.push(
          new PathLayer<{ trackId: string; kind: "aircraft" | "vessel"; path: [number, number][] }>({
            id: "track-trails",
            data: sanitizedTrailSegments,
            opacity: dim(selection?.kind === "track" || focusedAlert !== null),
            getPath: (d) => d.path,
            getColor: (d) =>
              sanctionedMmsiSet.has(d.trackId)
                ? [...CLR_CRIMSON, 185]
                : [...CLR_STEEL, 68],
            widthMinPixels: 0.85,
          })
        );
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
            const baseA = dr?.isStale ? 150 : 245;
            return [255, 255, 255, keep ? baseA : 26];
          },
          getAngle: (d) => -d.heading_deg,
          getSize: (d) => {
            if (sanctionedMmsiSet.has(d.track_id)) return 26;
            return d.kind === "vessel" ? 18 : 22;
          },
          sizeMinPixels: 16,
          sizeMaxPixels: 32,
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

    // 15. Merged Worldwide + On-Zoom Live ADS-B Aircraft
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
                : a.source_id === "adsb_lol_live"
                  ? "[LIVE] "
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
            return [255, 255, 255, keep ? 230 : 26];
          },
          getSize: (d) => (isCriticalLevel(d.level) ? 28 : 22),
          sizeMinPixels: 18,
          sizeMaxPixels: 34,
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

    // 17. Fusion Alert Markers (precision flat reticles)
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
              return [255, 255, 255, keep ? 245 : 24];
            },
            getSize: (d) => (d.severity === "critical" ? 28 : 22),
            sizeMinPixels: 18,
            sizeMaxPixels: 34,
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
          radiusMaxPixels: 15,
          filled: false,
          stroked: true,
          getLineColor: (d) =>
            d.key === spotlight.activeFocusKey
              ? [...CLR_BONE, 245]
              : d.tier === "critical"
                ? [...CLR_CRIMSON, 235]
                : d.tier === "watch"
                  ? [...CLR_SAND, 215]
                  : [...CLR_BONE, 190],
          lineWidthMinPixels: 1.25,
        }),
        new TextLayer<FocusNodeBadge>({
          id: "spotlight-leader-stems",
          data: spotlight.badges.slice(0, 8),
          characterSet: ["│"],
          getPosition: (d) => d.pos,
          getText: () => "│",
          getSize: 11,
          getColor: (d) =>
            d.tier === "critical" ? [...CLR_CRIMSON, 210] : [...CLR_STEEL, 190],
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

    // 19. Focused Alert Precision Reticle Ring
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
          getLineColor: [...CLR_BONE, 230],
          lineWidthMinPixels: 1.15,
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
    orbitsWithTracks,
    liveOrbits,
    readableSatLabels,
    sarDetections,
    visibleEntities,
    visibleEvents,
    animatedTracks,
    sanitizedTrailSegments,
    trackDrMap,
    animatedAdsb,
    adsbDrMap,
    extraLayers,
    alerts,
    hotspots,
    sanctionedMmsiSet,
    linkedEntityIds,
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
      {viewState.zoom < 3.6 && <div className="globe-atmosphere" aria-hidden="true" />}

      <div className="globe-layer-host">
        <DeckGL
          views={globeView}
          viewState={viewState as never}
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

      {/* Whisper-quiet top-left Theater switcher */}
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
                ? "#D13D45"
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
