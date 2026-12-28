import { useMemo, useState } from "react";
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
import { Crosshair, Layers, Minus, Plus, ShieldAlert } from "lucide-react";
import { getEntityIcon, getEventIcon, ICONS } from "../../lib/icons";
import {
  EMERGENCY_SQUAWKS,
  formatFlightLevel,
  haversineKm,
  MAJOR_NODE_NAMES,
} from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";
import type {
  AdsbAircraft,
  EntityItem,
  EventEntityLinkItem,
  EventItem,
  EventLinkItem,
  FusionAlert,
  GpsJamCell,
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

// Dense longitude-ring sphere polygon (>= 180 segments per edge) for smooth matte base ocean
function buildPolarCap(latStart: number, latPole: number, segments = 180): Feature {
  const ring: [number, number][] = [];
  for (let i = 0; i <= segments; i++) {
    const lon = -180 + (360 * i) / segments;
    ring.push([lon, latStart]);
  }
  for (let i = segments; i >= 0; i--) {
    const lon = -180 + (360 * i) / segments;
    ring.push([lon, latPole]);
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

// Polar caps covering EPSG:3857 tile termination at ±85.0511° latitude
const NORTH_POLAR_CAP = buildPolarCap(84.2, 89.95, 180);
const SOUTH_POLAR_CAP = buildPolarCap(-89.95, -84.2, 180);

// Subtle polar/high-latitude graticule parallels so poles look cartographically crisp
const GRATICULE_PATHS: { path: [number, number][] }[] = [
  { path: buildParallelRing(80, 180) },
  { path: buildParallelRing(75, 180) },
  { path: buildParallelRing(60, 180) },
  { path: buildParallelRing(0, 180) },
  { path: buildParallelRing(-60, 180) },
];

function shortSatLabel(name: string): string {
  const up = name.toUpperCase();
  if (up.includes("ISS")) return "ISS";
  const m = /SENTINEL[- ]?([0-9]+[A-Z]?)/.exec(up);
  if (m) return `S-${m[1]}`;
  return name.slice(0, 8);
}

const GROUND_OVERLAY_PARAMS = {
  depthWriteEnabled: false,
  depthCompare: "always" as const,
};

function isFeaturedCubaCable(geomId: string, name: string): boolean {
  const s = `${geomId} ${name}`.toLowerCase();
  return s.includes("alba-1") || s.includes("arimao");
}

interface FocusArc {
  id: string;
  src: [number, number];
  dst: [number, number];
  colorSrc: [number, number, number, number];
  colorDst: [number, number, number, number];
  label: string;
}

interface GlobeViewportProps {
  onEmptyClick: (lat: number, lon: number) => void;
  onFocusAlert: (al: FusionAlert) => void;
}

export function GlobeViewport({ onEmptyClick, onFocusAlert }: GlobeViewportProps) {
  const [hoveredGeomId, setHoveredGeomId] = useState<string | null>(null);

  const basemap = useTerminalStore((s) => s.basemap);
  const showLabelsOverlay = useTerminalStore((s) => s.showLabelsOverlay);
  const s2Enabled = useTerminalStore((s) => s.s2Enabled);
  const s2Scene = useTerminalStore((s) => s.s2Scene);
  const s2Opacity = useTerminalStore((s) => s.s2Opacity);
  const layers = useTerminalStore((s) => s.layers);
  const selectedAoi = useTerminalStore((s) => s.selectedAoi);
  const globalScope = useTerminalStore((s) => s.globalScope);
  const aois = useTerminalStore((s) => s.aois);
  const viewState = useTerminalStore((s) => s.viewState);
  const setViewState = useTerminalStore((s) => s.setViewState);
  const setActivePresetId = useTerminalStore((s) => s.setActivePresetId);
  const resetCamera = useTerminalStore((s) => s.resetCamera);
  const layerDockOpen = useTerminalStore((s) => s.layerDockOpen);
  const setLayerDockOpen = useTerminalStore((s) => s.setLayerDockOpen);

  const snapshot = useTerminalStore((s) => s.snapshot);
  const vectors = useTerminalStore((s) => s.vectors);
  const orbits = useTerminalStore((s) => s.orbits);
  const weather = useTerminalStore((s) => s.weather);
  const sarDetections = useTerminalStore((s) => s.sarDetections);
  const alerts = useTerminalStore((s) => s.alerts);
  const extraLayers = useTerminalStore((s) => s.extraLayers);

  const selection = useTerminalStore((s) => s.selection);
  const focusedAlert = useTerminalStore((s) => s.focusedAlert);
  const setSelection = useTerminalStore((s) => s.setSelection);
  const setFocusedAlert = useTerminalStore((s) => s.setFocusedAlert);
  const setHoverTooltip = useTerminalStore((s) => s.setHoverTooltip);

  const tV = useTerminalStore((s) => s.tV);
  const tK = useTerminalStore((s) => s.tK);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const effectiveTk = lockTk ? tV : tK;

  // CRITICAL deck.gl v10 fix: `resolution` is subdivision intervals around 360° Earth!
  // `resolution: 10` produced 36° flat decagon facets. `resolution: 180` produces silky 2.0° geodesic curves.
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

  const criticalAlerts = useMemo(
    () => alerts.filter((a) => a.severity === "critical" && !a.suppressed_reason).slice(0, 4),
    [alerts]
  );

  const visibleEvents = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.events.filter((e) => {
      if (e.lat === null || e.lon === null) return false;
      if (e.source_id === "usgs_eq" || e.source_id === "ign_eq") return layers.quakes;
      if (e.source_id === "gdelt_events") return layers.gdelt;
      if (e.source_id === "nasa_firms") return layers.firms;
      if (e.source_id === "gdacs" || e.source_id === "nasa_eonet" || e.source_id === "safecast")
        return layers.globalHazards;
      if (e.event_type === "cyber_outage" || e.event_type === "internet_outage")
        return layers.cyber;
      return true;
    });
  }, [snapshot, layers]);

  const coarseEvents = useMemo(
    () =>
      visibleEvents.filter(
        (e) => e.geo_precision === "country" || e.geo_precision === "admin1"
      ),
    [visibleEvents]
  );

  const visibleEntities = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.entities.filter((e) => {
      if (e.entity_type === "power_plant" || e.entity_type === "substation")
        return layers.powerPoints;
      if (
        e.entity_type === "landing_point" ||
        e.entity_type === "sdr_receiver" ||
        e.entity_type === "camera"
      )
        return layers.globalInfra;
      return layers.infraCore;
    });
  }, [snapshot, layers.infraCore, layers.powerPoints, layers.globalInfra]);

  const visibleTracks = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.tracks.filter((tr) =>
      tr.kind === "aircraft" ? layers.opensky : layers.ais
    );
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
    for (const tr of visibleTracks) if (tr.h3_r5) map.set(tr.h3_r5, (map.get(tr.h3_r5) ?? 0) + 1);
    return Array.from(map.entries()).map(([hex, count]) => ({ hex, count }));
  }, [visibleEvents, visibleTracks]);

  const focusArcs = useMemo<FocusArc[]>(() => {
    if (!focusedAlert || focusedAlert.lat === null || focusedAlert.lon === null) return [];
    const aLat = focusedAlert.lat;
    const aLon = focusedAlert.lon;
    const out: FocusArc[] = [];
    if (extraLayers?.gpsjam_cells) {
      const nearby = extraLayers.gpsjam_cells
        .map((c) => ({ c, d: haversineKm(aLat, aLon, c.lat, c.lon) }))
        .filter((x) => x.d <= 180 && x.d > 2)
        .sort((a, b) => a.d - b.d)
        .slice(0, 5);
      for (const { c, d } of nearby) {
        out.push({
          id: `ew-${c.h3_hex}`,
          src: [aLon, aLat],
          dst: [c.lon, c.lat],
          colorSrc: [201, 59, 67, 235],
          colorDst: [199, 138, 46, 200],
          label: `Nearby GPSJam ${Math.round(c.score * 100)}% (${d.toFixed(0)} km)`,
        });
      }
    }
    if (snapshot?.entities) {
      const nearEnts = snapshot.entities
        .map((e) => ({ e, d: haversineKm(aLat, aLon, e.lat, e.lon) }))
        .filter((x) => x.d <= 80 && x.d > 0.5)
        .sort((a, b) => a.d - b.d)
        .slice(0, 4);
      for (const { e, d } of nearEnts) {
        out.push({
          id: `ent-${e.entity_id}`,
          src: [aLon, aLat],
          dst: [e.lon, e.lat],
          colorSrc: [201, 59, 67, 225],
          colorDst: [79, 138, 148, 210],
          label: `${e.name} (${d.toFixed(1)} km)`,
        });
      }
    }
    return out;
  }, [focusedAlert, extraLayers, snapshot]);

  // Visible satellites filtered so far-horizon / extreme-polar labels don't clip the limb
  const readableSatLabels = useMemo(() => {
    return orbits.filter((s) => {
      if (Math.abs(s.lat) > 72 && viewState.zoom < 3.5) return false;
      const distDeg = haversineKm(viewState.latitude, viewState.longitude, s.lat, s.lon) / 111.32;
      if (viewState.zoom < 3.0 && distDeg > 78) return false;
      return true;
    });
  }, [orbits, viewState.latitude, viewState.longitude, viewState.zoom]);

  const deckLayers = useMemo<LayersList>(() => {
    const out: LayersList = [];
    const isFocused = selection !== null || focusedAlert !== null;
    const dim = (keep: boolean) => (!isFocused || keep ? 1.0 : 0.16);
    const useVectorWide = basemap === "offline" || (basemap === "dark" && viewState.zoom < 4.5);

    // 1. Matte Ocean Base Sphere + Polar Caps + Crisp Vector Coastlines (Wide Zoom) or Esri Tiles (Tight Zoom)
    if (useVectorWide) {
      out.push(
        new GeoJsonLayer({
          id: "matte-ocean-sphere",
          data: OCEAN_SPHERE,
          filled: true,
          stroked: false,
          getFillColor: [10, 12, 16, 255],
        }),
        new GeoJsonLayer({
          id: "vector-land-50m",
          data: COUNTRIES_GEOJSON,
          filled: true,
          stroked: true,
          getFillColor: [20, 24, 30, 255],
          getLineColor: [44, 51, 61, 220],
          lineWidthMinPixels: 0.7,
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
        // Seamless polar cap fill covering EPSG:3857 ±85.0511° termination
        out.push(
          new GeoJsonLayer({
            id: "polar-caps",
            data: { type: "FeatureCollection", features: [NORTH_POLAR_CAP, SOUTH_POLAR_CAP] },
            filled: true,
            stroked: false,
            getFillColor: basemap === "satellite" ? [15, 22, 30, 255] : [14, 17, 22, 255],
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
            opacity: basemap === "satellite" ? 0.42 : 0.55,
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

    // Subtle cartographic graticule circles (keeps poles intentional & legible without clipping at high zoom)
    if (viewState.zoom < 7.0) {
      out.push(
        new PathLayer<{ path: [number, number][] }>({
          id: "graticule-parallels",
          data: GRATICULE_PATHS,
          getPath: (d) => d.path,
          getColor: [29, 34, 41, 185],
          widthMinPixels: 0.7,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }

    // 2. Sentinel-2 L2A AOI Overlay (softly attenuate low-res quicklook past Z 11.5)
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

    // 3. Quiet Desaturated Reference Infrastructure Vectors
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
                return p?.fir_id === "MUFH" ? [201, 59, 67, 18] : [0, 0, 0, 0];
              }
              return [201, 59, 67, Math.round(22 * dim(false))];
            }
            if (lt === "anchorage") return [79, 138, 148, Math.round(20 * dim(false))];
            return [0, 0, 0, 0];
          },
          getLineColor: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const lt = String(p?.layer_type ?? "");
            const gid = String(p?.geom_id ?? "");
            const nm = String(p?.name ?? "");
            const hov = hoveredGeomId !== null && gid === hoveredGeomId;
            if (lt === "submarine_cable") {
              if (hov) return [122, 176, 185, 235];
              if (inCubaTheater && isFeaturedCubaCable(gid, nm)) {
                return [102, 178, 190, Math.round(215 * dim(false))];
              }
              return [79, 138, 148, Math.round(68 * dim(false))];
            }
            if (lt === "pipeline")
              return hov ? [223, 176, 93, 220] : [179, 116, 58, Math.round(115 * dim(false))];
            if (lt === "power_line") return [179, 116, 58, Math.round(90 * dim(false))];
            if (lt === "military_zone") {
              if (p?.kind === "airspace_fir") {
                return p?.fir_id === "MUFH"
                  ? [201, 59, 67, Math.round(215 * dim(false))]
                  : [107, 114, 128, Math.round(90 * dim(false))];
              }
              return [201, 59, 67, Math.round(145 * dim(false))];
            }
            if (lt === "anchorage") return [79, 138, 148, Math.round(125 * dim(false))];
            if (lt === "rail") return [122, 131, 143, Math.round(110 * dim(false))];
            return [107, 114, 128, Math.round(80 * dim(false))];
          },
          getLineWidth: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const gid = String(p?.geom_id ?? "");
            const nm = String(p?.name ?? "");
            if (hoveredGeomId !== null && gid === hoveredGeomId) return 2.4;
            if (p?.kind === "airspace_fir") return p?.fir_id === "MUFH" ? 1.8 : 0.8;
            if (inCubaTheater && isFeaturedCubaCable(gid, nm)) return 2.2;
            return String(p?.layer_type ?? "") === "submarine_cable" ? 0.85 : 1.1;
          },
          lineWidthUnits: "pixels",
          lineWidthMinPixels: 0.75,
          updateTriggers: {
            getLineColor: [hoveredGeomId, isFocused, inCubaTheater],
            getLineWidth: [hoveredGeomId, inCubaTheater],
          },
          pickable: true,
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
            getSize: 9.5,
            getColor: [130, 202, 214, 235],
            getBackgroundColor: [15, 18, 22, 210],
            background: true,
            backgroundPadding: [3, 1],
            fontFamily: "JetBrains Mono Variable, ui-monospace, monospace",
          })
        );
      }
    }

    // 4. AOI Boundary (subtle neutral hairline)
    if (layers.aoiBox && aoiBoxFeature) {
      out.push(
        new GeoJsonLayer({
          id: "aoi-box",
          data: aoiBoxFeature,
          filled: false,
          stroked: true,
          getLineColor: [154, 163, 174, 150],
          lineWidthMinPixels: 1,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }

    // 5. H3 Density Hexes
    if (layers.h3Hex && h3Counts.length > 0) {
      out.push(
        new H3HexagonLayer<{ hex: string; count: number }>({
          id: "h3-hex-density",
          data: h3Counts,
          getHexagon: (d) => d.hex,
          getFillColor: (d) => [79, 138, 148, Math.min(115, 22 + d.count * 16)],
          getLineColor: [79, 138, 148, 135],
          lineWidthMinPixels: 0.8,
          extruded: false,
          parameters: GROUND_OVERLAY_PARAMS,
        })
      );
    }

    // 6. GPSJam H3 r4 Interference (muted amber)
    if (layers.gpsjam && extraLayers && extraLayers.gpsjam_cells.length > 0) {
      out.push(
        new H3HexagonLayer<GpsJamCell>({
          id: "gpsjam-h3-layer",
          data: extraLayers.gpsjam_cells,
          opacity:
            focusedAlert?.alert_type === "ew_jamming_candidate" ||
            focusedAlert?.alert_type === "sanctioned_or_dark_vessel"
              ? 0.88
              : dim(false) * 0.9,
          getHexagon: (d) => d.h3_hex,
          extruded: false,
          filled: true,
          stroked: true,
          parameters: GROUND_OVERLAY_PARAMS,
          getFillColor: (d) => [
            Math.round(180 + d.score * 25),
            Math.max(60, Math.round(145 - d.score * 85)),
            42,
            Math.min(165, Math.round(52 + d.score * 100)),
          ],
          getLineColor: [199, 138, 46, 150],
          lineWidthMinPixels: 0.8,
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
          getLineColor: [199, 138, 46, 130],
          lineWidthMinPixels: 1,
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
          opacity: dim(false) * 0.72,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.windArrow,
          getAngle: (d) => -((d.wind_direction_10m_deg ?? 0) + 180),
          getSize: (d) => 13 + Math.min(10, (d.wind_speed_10m_ms ?? 0) * 1.0),
          sizeMinPixels: 11,
          sizeMaxPixels: 22,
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

    // 9. Desaturated Silver Satellite Orbits (sgp4) — Zero Purple!
    if (layers.orbits && orbits.length > 0) {
      const orbitSegs = orbits.flatMap((s) =>
        s.ground_track_segments.map((seg) => ({
          name: s.name,
          seg,
          constellation: s.constellation,
        }))
      );
      out.push(
        new PathLayer<{ name: string; seg: [number, number][]; constellation: string }>({
          id: "orbit-tracks",
          data: orbitSegs,
          opacity: dim(selection?.kind === "orbit"),
          getPath: (d) => d.seg,
          getColor: (d) =>
            d.constellation === "sar" ? [184, 192, 202, 78] : [154, 163, 174, 58],
          widthMinPixels: viewState.zoom < 4.5 ? 1.1 : 0.85,
        }),
        new ScatterplotLayer<OrbitSat>({
          id: "orbit-footprints",
          data: orbits,
          opacity: dim(selection?.kind === "orbit"),
          getPosition: (d) => [d.lon, d.lat],
          getRadius: (d) => d.footprint_radius_m,
          filled: true,
          stroked: true,
          getFillColor: [184, 192, 202, 10],
          getLineColor: [184, 192, 202, 70],
          lineWidthMinPixels: 0.75,
        }),
        new IconLayer<OrbitSat>({
          id: "orbit-sats",
          data: orbits,
          opacity: dim(selection?.kind === "orbit"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.satellite,
          getSize: 22,
          sizeMinPixels: 16,
          sizeMaxPixels: 26,
          pickable: true,
          onClick: (info: PickingInfo<OrbitSat>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "orbit", data: info.object }, true);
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
              text: `${s.name} (NORAD ${s.norad_id})\nalt ${s.alt_km} km · v ${s.vel_kms} km/s`,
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
          getSize: 9,
          getColor: [200, 206, 214, 215],
          getBackgroundColor: [15, 18, 22, 210],
          background: true,
          backgroundPadding: [3, 1],
          getPixelOffset: [0, -17],
          fontFamily: "JetBrains Mono Variable, ui-monospace, monospace",
        })
      );
    }

    // 10. Geodesic Great-Circle Relationship Arcs
    if (layers.infraArcs && snapshot && snapshot.event_entity_links.length > 0) {
      out.push(
        new ArcLayer<EventEntityLinkItem>({
          id: "infra-arcs",
          data: snapshot.event_entity_links,
          greatCircle: true,
          numSegments: 64,
          wrapLongitude: true,
          opacity: dim(
            selection?.kind === "entity_link" ||
              selection?.kind === "entity" ||
              selection?.kind === "event"
          ),
          getSourcePosition: (d) => d.src_pos,
          getTargetPosition: (d) => d.dst_pos,
          getSourceColor: [201, 59, 67, 210],
          getTargetColor: [79, 138, 148, 200],
          getWidth: (d) => Math.max(1.2, d.score * 2.4),
          getHeight: 0.14,
          pickable: true,
          onClick: (info: PickingInfo<EventEntityLinkItem>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "entity_link", data: info.object }, true);
            }
          },
          onHover: (info: PickingInfo<EventEntityLinkItem>) => {
            setHoverTooltip(
              info.object
                ? {
                    x: info.x,
                    y: info.y,
                    text: `${info.object.relation_type}\n→ ${info.object.entity_name} (${Math.round(info.object.score * 100)}%)`,
                  }
                : null
            );
          },
        })
      );
    }

    if (layers.eventArcs && snapshot && snapshot.event_links.length > 0) {
      out.push(
        new ArcLayer<EventLinkItem>({
          id: "event-arcs",
          data: snapshot.event_links,
          greatCircle: true,
          numSegments: 64,
          wrapLongitude: true,
          opacity: dim(selection?.kind === "event_link" || selection?.kind === "event"),
          getSourcePosition: (d) => d.src_pos,
          getTargetPosition: (d) => d.dst_pos,
          getSourceColor: [199, 138, 46, 175],
          getTargetColor: [184, 192, 202, 135],
          getWidth: 1.2,
          getHeight: 0.16,
          pickable: true,
          onClick: (info: PickingInfo<EventLinkItem>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "event_link", data: info.object }, true);
            }
          },
          onHover: (info: PickingInfo<EventLinkItem>) => {
            setHoverTooltip(
              info.object
                ? {
                    x: info.x,
                    y: info.y,
                    text: `${info.object.relation_type} (${info.object.method_version})\nscore=${Math.round(info.object.score * 100)}%`,
                  }
                : null
            );
          },
        })
      );
    }

    if (focusArcs.length > 0) {
      out.push(
        new ArcLayer<FocusArc>({
          id: "focus-context-arcs",
          data: focusArcs,
          greatCircle: true,
          numSegments: 64,
          wrapLongitude: true,
          getSourcePosition: (d) => d.src,
          getTargetPosition: (d) => d.dst,
          getSourceColor: (d) => d.colorSrc,
          getTargetColor: (d) => d.colorDst,
          getWidth: 1.9,
          getHeight: 0.22,
          pickable: true,
          onHover: (info: PickingInfo<FocusArc>) => {
            setHoverTooltip(
              info.object ? { x: info.x, y: info.y, text: info.object.label } : null
            );
          },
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
              setSelection({ kind: "sar", data: info.object }, true);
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
          opacity: dim(selection?.kind === "entity" || selection?.kind === "entity_link"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => getEntityIcon(d.entity_type),
          getSize: (d) => (MAJOR_NODE_NAMES.has(d.name) ? 20 : 14),
          sizeMinPixels: 10,
          sizeMaxPixels: 24,
          pickable: true,
          onClick: (info: PickingInfo<EntityItem>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "entity", data: info.object }, true);
            }
          },
          onHover: (info: PickingInfo<EntityItem>) => {
            setHoverTooltip(
              info.object
                ? {
                    x: info.x,
                    y: info.y,
                    text: `${info.object.name}\n${info.object.entity_type.toUpperCase()}`,
                  }
                : null
            );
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
            getText: (d) =>
              d.name
                .replace("Port of ", "")
                .replace(" International Airport", " Intl")
                .replace("Royal Air Force ", "RAF "),
            getSize: 9.5,
            getColor: [228, 231, 235, 220],
            getBackgroundColor: [15, 18, 22, 220],
            background: true,
            backgroundPadding: [3, 1],
            getPixelOffset: [0, 16],
            fontFamily: "Inter Variable, system-ui, sans-serif",
          })
        );
      }
    }

    // 13. Events & Age-Decayed Seismic Rings
    if (visibleEvents.length > 0) {
      const tvMs = new Date(tV).getTime();
      const quakes = visibleEvents.filter(
        (e) => e.source_id === "usgs_eq" || e.source_id === "ign_eq"
      );
      const ageAlpha = (iso: string): number => {
        const dtMs = tvMs - new Date(iso).getTime();
        if (dtMs <= 86_400_000) return 230;
        if (dtMs <= 7 * 86_400_000) return 155;
        return 85;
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
            radiusMaxPixels: 38,
            filled: true,
            stroked: true,
            getFillColor: (d) => [201, 59, 67, Math.round(ageAlpha(d.event_time) * 0.16)],
            getLineColor: (d) => [201, 59, 67, ageAlpha(d.event_time)],
            lineWidthMinPixels: 1.2,
          })
        );
      }
      out.push(
        new IconLayer<EventItem>({
          id: "events-icons",
          data: visibleEvents,
          opacity: dim(selection?.kind === "event"),
          getPosition: (d) => [d.lon as number, d.lat as number],
          getIcon: (d) => getEventIcon(d.source_id, d.event_type),
          getColor: (d) => [255, 255, 255, ageAlpha(d.event_time)],
          getSize: (d) =>
            d.source_id === "usgs_eq" || d.source_id === "ign_eq" ? 24 : 18,
          sizeMinPixels: 13,
          sizeMaxPixels: 28,
          pickable: true,
          onClick: (info: PickingInfo<EventItem>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "event", data: info.object }, true);
            }
          },
          onHover: (info: PickingInfo<EventItem>) => {
            setHoverTooltip(
              info.object
                ? {
                    x: info.x,
                    y: info.y,
                    text: `${info.object.source_id.toUpperCase()} [${info.object.geo_precision}]\n${info.object.summary ?? info.object.logical_key}`,
                  }
                : null
            );
          },
        })
      );
    }

    // 14. Live Tracks (OpenSky & Digitraffic AIS with OFAC Sanctioned Highlighting)
    if (visibleTracks.length > 0) {
      if (layers.trails) {
        const trails = visibleTracks.filter((tr) => tr.trail.length >= 2);
        if (trails.length > 0) {
          out.push(
            new PathLayer<TrackItem>({
              id: "track-trails",
              data: trails,
              opacity: dim(selection?.kind === "track" || focusedAlert !== null),
              getPath: (d) => d.trail,
              getColor: (d) =>
                sanctionedMmsiSet.has(d.track_id)
                  ? [201, 59, 67, 230]
                  : d.kind === "aircraft"
                  ? [154, 163, 174, 150]
                  : [79, 138, 148, 135],
              widthMinPixels: 1.4,
            })
          );
        }
      }

      const sanctionedTracks = visibleTracks.filter((t) => sanctionedMmsiSet.has(t.track_id));
      if (sanctionedTracks.length > 0) {
        out.push(
          new ScatterplotLayer<TrackItem>({
            id: "sanctioned-vessel-halos",
            data: sanctionedTracks,
            getPosition: (d) => [d.lon, d.lat],
            getRadius: 12000,
            radiusMinPixels: 15,
            radiusMaxPixels: 34,
            filled: true,
            stroked: true,
            getFillColor: [201, 59, 67, 42],
            getLineColor: [201, 59, 67, 240],
            lineWidthMinPixels: 1.6,
          })
        );
      }

      out.push(
        new IconLayer<TrackItem>({
          id: "track-icons",
          data: visibleTracks,
          opacity: dim(selection?.kind === "track"),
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
          getAngle: (d) => -d.heading_deg,
          getSize: (d) => {
            if (sanctionedMmsiSet.has(d.track_id)) return 28;
            return d.kind === "vessel" ? 15 : 22;
          },
          sizeMinPixels: 10,
          sizeMaxPixels: 32,
          pickable: true,
          onClick: (info: PickingInfo<TrackItem>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "track", data: info.object }, true);
            }
          },
          onHover: (info: PickingInfo<TrackItem>) => {
            if (!info.object) {
              setHoverTooltip(null);
              return;
            }
            const t = info.object;
            const sancTag = sanctionedMmsiSet.has(t.track_id) ? "[OFAC SDN] " : "";
            const spd =
              t.kind === "aircraft"
                ? `${Math.round(t.velocity * 1.94384)} kt`
                : `${t.velocity.toFixed(1)} kn`;
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${sancTag}${t.label} (${t.track_id})\n${t.kind === "aircraft" ? formatFlightLevel(t.altitude_m) : "AIS"} · ${spd} · hdg ${Math.round(t.heading_deg)}°`,
            });
          },
        })
      );
    }

    // 15. adsb.lol Military & Regional ADS-B
    if (layers.adsbMil && extraLayers && extraLayers.adsb_aircraft.length > 0) {
      out.push(
        new IconLayer<AdsbAircraft>({
          id: "adsb-mil-layer",
          data: extraLayers.adsb_aircraft,
          opacity:
            focusedAlert?.alert_type === "ew_jamming_candidate" ? 1.0 : dim(selection?.kind === "adsb"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => {
            if (d.squawk && EMERGENCY_SQUAWKS.has(d.squawk)) return ICONS.aircraftAlert;
            return d.is_military ? ICONS.aircraftMil : ICONS.aircraftCivil;
          },
          getAngle: (d) => -(d.track_deg ?? 0),
          getSize: (d) => (d.is_military ? 20 : 17),
          sizeMinPixels: 12,
          sizeMaxPixels: 24,
          pickable: true,
          onClick: (info: PickingInfo<AdsbAircraft>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "adsb", data: info.object }, true);
            }
          },
          onHover: (info: PickingInfo<AdsbAircraft>) => {
            if (!info.object) {
              setHoverTooltip(null);
              return;
            }
            const a = info.object;
            setHoverTooltip({
              x: info.x,
              y: info.y,
              text: `${a.is_military ? "[MIL] " : ""}${a.callsign ?? a.icao24} (${a.aircraft_type ?? "?"})\nReg ${a.registration ?? "?"} · ${a.alt_baro_ft ?? "?"} ft · NACp ${a.nac_p ?? "?"}`,
            });
          },
        })
      );
    }

    // 16. Fusion Alert Beacons
    if (layers.alertBeacons && alerts.length > 0) {
      const geoAlerts = alerts.filter((a) => a.lat !== null && a.lon !== null && !a.suppressed_reason);
      if (geoAlerts.length > 0) {
        out.push(
          new ScatterplotLayer<FusionAlert>({
            id: "fusion-alert-beacons",
            data: geoAlerts,
            opacity: dim(focusedAlert !== null),
            getPosition: (d) => [d.lon as number, d.lat as number],
            getRadius: (d) => (d.severity === "critical" ? 28_000 : 16_000),
            radiusMinPixels: 5.5,
            radiusMaxPixels: 24,
            filled: true,
            stroked: true,
            getFillColor: (d) =>
              d.severity === "critical"
                ? [201, 59, 67, 58]
                : d.severity === "high"
                ? [199, 138, 46, 40]
                : [199, 138, 46, 26],
            getLineColor: (d) =>
              d.severity === "critical"
                ? [201, 59, 67, 235]
                : [199, 138, 46, 175],
            lineWidthMinPixels: 1.3,
            pickable: true,
            onClick: (info: PickingInfo<FusionAlert>) => {
              if (info.object) onFocusAlert(info.object);
            },
            onHover: (info: PickingInfo<FusionAlert>) => {
              if (!info.object) {
                setHoverTooltip(null);
                return;
              }
              const al = info.object;
              setHoverTooltip({
                x: info.x,
                y: info.y,
                text: `[${al.severity.toUpperCase()} · ${Math.round(al.score)}] ${al.title}\nClick to focus & inspect provenance`,
              });
            },
          })
        );
      }
    }

    // 17. Focused Alert Reticle
    if (focusedAlert && focusedAlert.lat !== null && focusedAlert.lon !== null) {
      out.push(
        new ScatterplotLayer<FusionAlert>({
          id: "focused-alert-halo",
          data: [focusedAlert],
          getPosition: (d) => [d.lon as number, d.lat as number],
          getRadius: 42_000,
          radiusMinPixels: 18,
          radiusMaxPixels: 56,
          filled: true,
          stroked: true,
          getFillColor: [201, 59, 67, 36],
          getLineColor: [228, 231, 235, 240],
          lineWidthMinPixels: 1.8,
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
    tV,
    filteredVectorFeatures,
    layers,
    aoiBoxFeature,
    h3Counts,
    coarseEvents,
    weather,
    orbits,
    readableSatLabels,
    sarDetections,
    snapshot,
    visibleEntities,
    visibleEvents,
    visibleTracks,
    extraLayers,
    alerts,
    sanctionedMmsiSet,
    focusArcs,
    hoveredGeomId,
    selection,
    focusedAlert,
    selectedAoi,
    viewState.zoom,
    setSelection,
    setFocusedAlert,
    setHoverTooltip,
    onFocusAlert,
  ]);

  return (
    <>
      <div className={`globe-layer-host ${basemap === "dark" && viewState.zoom >= 4.5 ? "dim-basemap" : ""}`}>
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

      {!layerDockOpen && (
        <button
          type="button"
          className="btn"
          style={{ position: "absolute", top: 10, left: 10, zIndex: 28 }}
          onClick={() => setLayerDockOpen(true)}
        >
          <Layers size={13} color="#9aa3ae" />
          Layers
        </button>
      )}

      {/* Flat Matte Camera Stack */}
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
          <Plus size={14} />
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
          <Minus size={14} />
        </button>
        <button
          type="button"
          className="cam-btn"
          aria-label="Reset camera"
          title="Reset camera to active AOI"
          onClick={resetCamera}
        >
          <Crosshair size={13} />
        </button>
      </div>

      {/* Minimal Matte Legend + Attribution */}
      <div className="globe-legend-bar">
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#c93b43" }} />
          OFAC
        </span>
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#4f8a94" }} />
          AIS
        </span>
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#9aa3ae" }} />
          Air
        </span>
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#c78a2e" }} />
          Mil / GPSJam
        </span>
        <span className="legend-item">
          <span className="legend-line" style={{ background: "#b8c0ca" }} />
          Orbit
        </span>
        <span className="legend-item">
          <span className="legend-line" style={{ background: "#4f8a94" }} />
          Cable
        </span>
        <span className="legend-item">
          <span className="legend-line" style={{ background: "#b3743a" }} />
          Pipeline
        </span>
      </div>

      <div className="globe-attribution">
        {basemap === "offline" || (basemap === "dark" && viewState.zoom < 4.5)
          ? "© Natural Earth 50m"
          : "© Esri"}{" "}
        · © Copernicus · © Digitraffic · © CelesTrak
      </div>

      {/* Flat Docked Critical Alert Ticker Strip */}
      <div className="alert-ticker-strip">
        <span className="ticker-label">
          <ShieldAlert size={12} />
          {criticalAlerts.length > 0 ? `${criticalAlerts.length} critical` : "Alerts"}
        </span>
        <div style={{ display: "flex", overflowX: "auto", scrollbarWidth: "none", flex: 1 }}>
          {criticalAlerts.length === 0 ? (
            <span style={{ padding: "0 10px", color: "var(--text-muted)", fontSize: 9.5 }}>
              No un-suppressed critical hits at active (T_v, T_k). Click empty map for 25 km Area Dossier.
            </span>
          ) : (
            criticalAlerts.map((al) => (
              <button
                key={al.id}
                type="button"
                className="ticker-item"
                onClick={() => onFocusAlert(al)}
                title={al.title}
              >
                <span style={{ color: "var(--sig-critical-soft)", fontWeight: 600 }}>
                  {Math.round(al.score)}
                </span>
                <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
                  {al.title}
                </span>
                <span style={{ color: "var(--text-muted)", fontSize: 10.5 }}>Focus</span>
              </button>
            ))
          )}
        </div>
      </div>
    </>
  );
}
