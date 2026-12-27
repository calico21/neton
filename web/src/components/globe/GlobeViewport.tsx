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

const OCEAN_SPHERE = {
  type: "Feature" as const,
  properties: {},
  geometry: {
    type: "Polygon" as const,
    coordinates: [[[-180, -85], [180, -85], [180, 85], [-180, 85], [-180, -85]]],
  },
};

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
  const resetCamera = useTerminalStore((s) => s.resetCamera);
  const layerDockOpen = useTerminalStore((s) => s.layerDockOpen);
  const setLayerDockOpen = useTerminalStore((s) => s.setLayerDockOpen);
  const inspectorOpen = useTerminalStore((s) => s.inspectorOpen);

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

  const globeView = useMemo(() => new GlobeView({ id: "globe", resolution: 10 }), []);

  // Cross-reference live AIS tracks with sanctioned vessel alerts by MMSI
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
    () => alerts.filter((a) => a.severity === "critical" && !a.suppressed_reason).slice(0, 2),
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

  // Synthesized Focus Mode arcs connecting a focused alert to nearby EW cells / vessels / infra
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
          colorSrc: [244, 63, 94, 240],
          colorDst: [251, 191, 36, 220],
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
          colorSrc: [244, 63, 94, 230],
          colorDst: [56, 189, 248, 220],
          label: `${e.name} (${d.toFixed(1)} km)`,
        });
      }
    }
    return out;
  }, [focusedAlert, extraLayers, snapshot]);

  const deckLayers = useMemo<LayersList>(() => {
    const out: LayersList = [];
    const isFocused = selection !== null || focusedAlert !== null;
    const dim = (keep: boolean) => (!isFocused || keep ? 1.0 : 0.18);

    // 1. Quiet Basemap (Zero-key Esri Dark Gray Canvas / Satellite / Natural Earth Vector)
    if (basemap === "satellite" || basemap === "dark") {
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
            });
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
              return new BitmapLayer(props, {
                data: undefined,
                image: props.data,
                bounds: [west, south, east, north],
              });
            },
          })
        );
      }
    } else {
      out.push(
        new GeoJsonLayer({
          id: "ocean-sphere",
          data: OCEAN_SPHERE,
          filled: true,
          stroked: false,
          getFillColor: [4, 9, 17, 255],
        }),
        new GeoJsonLayer({
          id: "land-countries",
          data: COUNTRIES_GEOJSON,
          filled: true,
          stroked: true,
          getFillColor: [14, 22, 34, 255],
          getLineColor: [58, 92, 128, 170],
          lineWidthMinPixels: 0.9,
        })
      );
    }

    // 2. Sentinel-2 L2A AOI Overlay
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

    // 3. Quiet Reference Infrastructure Vectors
    if (filteredVectorFeatures.length > 0) {
      out.push(
        new GeoJsonLayer({
          id: "infra-vectors",
          data: { type: "FeatureCollection", features: filteredVectorFeatures },
          filled: true,
          stroked: true,
          getFillColor: (f) => {
            const lt = String((f.properties as Record<string, unknown> | null)?.layer_type ?? "");
            if (lt === "military_zone") return [244, 63, 94, Math.round(28 * dim(false))];
            if (lt === "anchorage") return [56, 189, 248, Math.round(22 * dim(false))];
            return [0, 0, 0, 0];
          },
          getLineColor: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const lt = String(p?.layer_type ?? "");
            const gid = String(p?.geom_id ?? "");
            const hov = hoveredGeomId !== null && gid === hoveredGeomId;
            if (lt === "submarine_cable")
              return hov ? [34, 211, 238, 255] : [34, 211, 238, Math.round(88 * dim(false))];
            if (lt === "pipeline")
              return hov ? [251, 191, 36, 255] : [245, 158, 11, Math.round(135 * dim(false))];
            if (lt === "power_line") return [253, 224, 71, Math.round(115 * dim(false))];
            if (lt === "military_zone") return [244, 63, 94, Math.round(165 * dim(false))];
            if (lt === "anchorage") return [56, 189, 248, Math.round(135 * dim(false))];
            if (lt === "rail") return [167, 139, 250, Math.round(130 * dim(false))];
            return [148, 163, 184, Math.round(95 * dim(false))];
          },
          getLineWidth: (f) => {
            const p = f.properties as Record<string, unknown> | null;
            const gid = String(p?.geom_id ?? "");
            if (hoveredGeomId !== null && gid === hoveredGeomId) return 3;
            return String(p?.layer_type ?? "") === "submarine_cable" ? 1.1 : 1.4;
          },
          lineWidthMinPixels: 1,
          updateTriggers: { getLineColor: [hoveredGeomId, isFocused], getLineWidth: [hoveredGeomId] },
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
    }

    // 4. AOI Boundary
    if (layers.aoiBox && aoiBoxFeature) {
      out.push(
        new GeoJsonLayer({
          id: "aoi-box",
          data: aoiBoxFeature,
          filled: false,
          stroked: true,
          getLineColor: [56, 189, 248, 175],
          lineWidthMinPixels: 1.4,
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
          getFillColor: (d) => [56, 189, 248, Math.min(130, 26 + d.count * 18)],
          getLineColor: [56, 189, 248, 145],
          lineWidthMinPixels: 1,
          extruded: false,
        })
      );
    }

    // 6. GPSJam H3 r4 Interference
    if (layers.gpsjam && extraLayers && extraLayers.gpsjam_cells.length > 0) {
      out.push(
        new H3HexagonLayer<GpsJamCell>({
          id: "gpsjam-h3-layer",
          data: extraLayers.gpsjam_cells,
          opacity:
            focusedAlert?.alert_type === "ew_jamming_candidate" ||
            focusedAlert?.alert_type === "sanctioned_or_dark_vessel"
              ? 0.92
              : dim(false),
          getHexagon: (d) => d.h3_hex,
          extruded: false,
          filled: true,
          stroked: true,
          getFillColor: (d) => [
            239,
            Math.max(40, Math.round(180 - d.score * 160)),
            38,
            Math.min(195, Math.round(70 + d.score * 125)),
          ],
          getLineColor: [251, 191, 36, 175],
          lineWidthMinPixels: 0.9,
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
              text: `GPSJam ${g.h3_hex}\nInterference ${(g.score * 100).toFixed(1)}% (bad=${g.bad}/good=${g.good})\n${g.event_time.slice(0, 10)} daily aggregate`,
            });
          },
        })
      );
    }

    // 7. Coarse Geo Uncertainty Rings
    if (layers.uncertaintyRings && coarseEvents.length > 0) {
      out.push(
        new ScatterplotLayer<EventItem>({
          id: "coarse-rings",
          data: coarseEvents,
          getPosition: (d) => [d.lon as number, d.lat as number],
          getRadius: (d) => Math.min(d.geo_radius_m ?? 75_000, 120_000),
          filled: false,
          stroked: true,
          getLineColor: [245, 158, 11, 150],
          lineWidthMinPixels: 1.5,
        })
      );
    }

    // 8. Weather Wind Vectors (zoom >= 5.5)
    if (layers.weather && weather.length > 0 && viewState.zoom >= 5.5) {
      out.push(
        new IconLayer<WeatherPoint>({
          id: "weather-wind",
          data: weather,
          opacity: dim(false) * 0.85,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.windArrow,
          getAngle: (d) => -((d.wind_direction_10m_deg ?? 0) + 180),
          getSize: (d) => 15 + Math.min(12, (d.wind_speed_10m_ms ?? 0) * 1.1),
          sizeMinPixels: 13,
          sizeMaxPixels: 25,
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
              text: `WIND ${w.wind_speed_10m_ms?.toFixed(1) ?? "?"} m/s @ ${Math.round(w.wind_direction_10m_deg ?? 0)}°\nWAVE ${w.wave_height_m?.toFixed(2) ?? "—"}m · SST ${w.sea_surface_temp_c?.toFixed(1) ?? "—"}°C\nNO2 ${w.no2?.toFixed(1) ?? "—"} · PM2.5 ${w.pm2_5?.toFixed(1) ?? "—"}`,
            });
          },
        })
      );
    }

    // 9. Satellite Orbits (sgp4)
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
            d.constellation === "sar" ? [244, 114, 182, 200] : [192, 132, 252, 185],
          widthMinPixels: viewState.zoom < 4.5 ? 2.1 : 1.4,
        }),
        new ScatterplotLayer<OrbitSat>({
          id: "orbit-footprints",
          data: orbits,
          opacity: dim(selection?.kind === "orbit"),
          getPosition: (d) => [d.lon, d.lat],
          getRadius: (d) => d.footprint_radius_m,
          filled: true,
          stroked: true,
          getFillColor: (d) =>
            d.constellation === "sar" ? [244, 114, 182, 18] : [192, 132, 252, 16],
          getLineColor: (d) =>
            d.constellation === "sar" ? [244, 114, 182, 125] : [192, 132, 252, 125],
          lineWidthMinPixels: 1,
        }),
        new IconLayer<OrbitSat>({
          id: "orbit-sats",
          data: orbits,
          opacity: dim(selection?.kind === "orbit"),
          getPosition: (d) => [d.lon, d.lat],
          getIcon: () => ICONS.satellite,
          getSize: 28,
          sizeMinPixels: 20,
          sizeMaxPixels: 34,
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
          data: orbits,
          opacity: dim(selection?.kind === "orbit"),
          getPosition: (d) => [d.lon, d.lat],
          getText: (d) => `${d.name} · ${d.alt_km}km`,
          getSize: 10,
          getColor: [233, 213, 255, 240],
          getBackgroundColor: [8, 12, 22, 195],
          background: true,
          backgroundPadding: [4, 2],
          getPixelOffset: [0, -21],
          fontFamily: "JetBrains Mono Variable, ui-monospace, monospace",
        })
      );
    }

    // 10. Relationship Arcs (Infra Exposure, Event Cooc, Focus Synthesized Arcs)
    if (layers.infraArcs && snapshot && snapshot.event_entity_links.length > 0) {
      out.push(
        new ArcLayer<EventEntityLinkItem>({
          id: "infra-arcs",
          data: snapshot.event_entity_links,
          opacity: dim(
            selection?.kind === "entity_link" ||
              selection?.kind === "entity" ||
              selection?.kind === "event"
          ),
          getSourcePosition: (d) => d.src_pos,
          getTargetPosition: (d) => d.dst_pos,
          getSourceColor: [244, 63, 94, 235],
          getTargetColor: [56, 189, 248, 235],
          getWidth: (d) => Math.max(1.8, d.score * 3.8),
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
          opacity: dim(selection?.kind === "event_link" || selection?.kind === "event"),
          getSourcePosition: (d) => d.src_pos,
          getTargetPosition: (d) => d.dst_pos,
          getSourceColor: [245, 158, 11, 225],
          getTargetColor: [251, 191, 36, 175],
          getWidth: 2,
          getHeight: 0.16,
          pickable: true,
          onClick: (info: PickingInfo<EventLinkItem>) => {
            if (info.object) {
              setFocusedAlert(null);
              setSelection({ kind: "event_link", data: info.object }, true);
            }
          },
        })
      );
    }

    if (focusArcs.length > 0) {
      out.push(
        new ArcLayer<FocusArc>({
          id: "focus-context-arcs",
          data: focusArcs,
          getSourcePosition: (d) => d.src,
          getTargetPosition: (d) => d.dst,
          getSourceColor: (d) => d.colorSrc,
          getTargetColor: (d) => d.colorDst,
          getWidth: 2.6,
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
          getSize: 20,
          sizeMinPixels: 14,
          sizeMaxPixels: 24,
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
              text: `S-1 CFAR (Preview)\nsnr=${d.snr_db ?? "?"} dB · score=${d.score}\n${d.detector_version}`,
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
          getSize: (d) => (MAJOR_NODE_NAMES.has(d.name) ? 24 : 17),
          sizeMinPixels: 12,
          sizeMaxPixels: 28,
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
      if (viewState.zoom >= 7.8) {
        const lbls = visibleEntities.filter(
          (e) =>
            (viewState.zoom >= 10.2 && e.entity_type !== "landing_point") ||
            (MAJOR_NODE_NAMES.has(e.name) && e.name !== "Royal Air Force Gibraltar") ||
            (viewState.zoom >= 10.0 && e.name === "Royal Air Force Gibraltar")
        );
        out.push(
          new TextLayer<EntityItem>({
            id: "osm-labels",
            data: lbls,
            opacity: dim(selection?.kind === "entity"),
            getPosition: (d) => [d.lon, d.lat],
            getText: (d) =>
              d.name
                .replace("Port of ", "")
                .replace(" International Airport", " Intl")
                .replace("Royal Air Force ", "RAF "),
            getSize: 10,
            getColor: [216, 232, 248, 225],
            getBackgroundColor: [6, 11, 19, 195],
            background: true,
            backgroundPadding: [4, 2],
            getPixelOffset: [0, 18],
            fontFamily: "JetBrains Mono Variable, ui-monospace, monospace",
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
        if (dtMs <= 86_400_000) return 240;
        if (dtMs <= 7 * 86_400_000) return 170;
        return 100;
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
            radiusMinPixels: 6,
            radiusMaxPixels: 42,
            filled: true,
            stroked: true,
            getFillColor: (d) => [245, 158, 11, Math.round(ageAlpha(d.event_time) * 0.22)],
            getLineColor: (d) => [251, 146, 60, ageAlpha(d.event_time)],
            lineWidthMinPixels: 1.4,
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
            d.source_id === "usgs_eq" || d.source_id === "ign_eq" ? 28 : 22,
          sizeMinPixels: 16,
          sizeMaxPixels: 34,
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

    // 14. Live Tracks (OpenSky & Digitraffic AIS with Sanctioned Vessel Highlighting)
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
                  ? [244, 63, 94, 240]
                  : d.kind === "aircraft"
                  ? [16, 185, 129, 200]
                  : [56, 189, 248, 180],
              widthMinPixels: 2,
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
            radiusMinPixels: 18,
            radiusMaxPixels: 38,
            filled: true,
            stroked: true,
            getFillColor: [244, 63, 94, 52],
            getLineColor: [251, 113, 133, 255],
            lineWidthMinPixels: 2,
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
            if (sanctionedMmsiSet.has(d.track_id)) return 32;
            return d.kind === "vessel" ? 18 : 26;
          },
          sizeMinPixels: 12,
          sizeMaxPixels: 36,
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
            const sancTag = sanctionedMmsiSet.has(t.track_id) ? "[OFAC SDN HIT] " : "";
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
          getSize: (d) => (d.is_military ? 24 : 20),
          sizeMinPixels: 14,
          sizeMaxPixels: 28,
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
            getRadius: (d) => (d.severity === "critical" ? 30_000 : 18_000),
            radiusMinPixels: 7,
            radiusMaxPixels: 28,
            filled: true,
            stroked: true,
            getFillColor: (d) =>
              d.severity === "critical"
                ? [244, 63, 94, 72]
                : d.severity === "high"
                ? [251, 146, 60, 48]
                : [251, 191, 36, 35],
            getLineColor: (d) =>
              d.severity === "critical"
                ? [251, 113, 133, 255]
                : d.severity === "high"
                ? [251, 146, 60, 215]
                : [251, 191, 36, 170],
            lineWidthMinPixels: 1.6,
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

    // 17. Focused Alert Halo
    if (focusedAlert && focusedAlert.lat !== null && focusedAlert.lon !== null) {
      out.push(
        new ScatterplotLayer<FusionAlert>({
          id: "focused-alert-halo",
          data: [focusedAlert],
          getPosition: (d) => [d.lon as number, d.lat as number],
          getRadius: 45_000,
          radiusMinPixels: 22,
          radiusMaxPixels: 64,
          filled: true,
          stroked: true,
          getFillColor: [244, 63, 94, 48],
          getLineColor: [255, 228, 230, 255],
          lineWidthMinPixels: 2.5,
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
    viewState.zoom,
    setSelection,
    setFocusedAlert,
    setHoverTooltip,
    onFocusAlert,
  ]);

  return (
    <>
      <div className="globe-layer-host">
        <DeckGL
          views={globeView}
          viewState={viewState}
          onViewStateChange={({ viewState: next }: { viewState: unknown }) =>
            setViewState(next as typeof viewState)
          }
          controller={true}
          layers={deckLayers}
          onClick={(info) => {
            if (!info.object && info.coordinate && info.coordinate.length >= 2) {
              onEmptyClick(info.coordinate[1], info.coordinate[0]);
            }
          }}
        />
      </div>

      {/* Layer Dock toggle pill when collapsed */}
      {!layerDockOpen && (
        <button
          type="button"
          className="btn glass"
          style={{ position: "absolute", top: 68, left: 12, zIndex: 28 }}
          onClick={() => setLayerDockOpen(true)}
        >
          <Layers size={14} color="#38bdf8" />
          Layers
        </button>
      )}

      {/* Camera Controls */}
      <div className={`cam-stack ${inspectorOpen ? "shifted" : ""}`}>
        <button
          type="button"
          className="cam-btn glass"
          aria-label="Zoom in"
          onClick={() =>
            setViewState((v) => ({ ...v, zoom: Math.min(v.maxZoom, v.zoom + 0.8) }))
          }
        >
          <Plus size={15} />
        </button>
        <button
          type="button"
          className="cam-btn glass"
          aria-label="Zoom out"
          onClick={() =>
            setViewState((v) => ({ ...v, zoom: Math.max(v.minZoom, v.zoom - 0.8) }))
          }
        >
          <Minus size={15} />
        </button>
        <button
          type="button"
          className="cam-btn glass"
          aria-label="Reset camera"
          title="Reset camera to active AOI"
          onClick={resetCamera}
        >
          <Crosshair size={14} />
        </button>
      </div>

      {/* Critical Alert Quick-Jump Pill (bottom-right when Inspector closed) */}
      {!inspectorOpen && criticalAlerts.length > 0 && (
        <div className="critical-pill-stack">
          {criticalAlerts.map((al) => (
            <button
              key={al.id}
              type="button"
              className="critical-card"
              onClick={() => onFocusAlert(al)}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                <span className="badge badge-critical">
                  <ShieldAlert size={10} />
                  CRITICAL · {Math.round(al.score)}
                </span>
                <span className="mono" style={{ fontSize: 9.5, color: "#fda4af" }}>
                  Focus ↗
                </span>
              </div>
              <div style={{ fontSize: 11.5, fontWeight: 600, color: "#fff1f2", lineHeight: 1.25 }}>
                {al.title}
              </div>
              <div className="mono" style={{ fontSize: 9.5, color: "rgba(255,228,230,0.72)" }}>
                OFAC SDN ↔ Live Baltic AIS
              </div>
            </button>
          ))}
        </div>
      )}

      {/* Quiet Compact Legend */}
      <div className={`globe-legend glass ${layerDockOpen ? "shifted" : ""}`}>
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#f43f5e" }} />
          OFAC Hit
        </span>
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#38bdf8" }} />
          AIS
        </span>
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#10b981" }} />
          Civil Air
        </span>
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#fb923c" }} />
          Mil Air
        </span>
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#c084fc" }} />
          Orbit
        </span>
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#f472b6" }} />
          S-1 CFAR (Preview)
        </span>
        <span className="legend-item">
          <span className="legend-dot" style={{ background: "#ef4444" }} />
          GPSJam
        </span>
        <span className="legend-item">
          <span className="legend-line" style={{ background: "#22d3ee" }} />
          Cable
        </span>
        <span className="legend-item">
          <span className="legend-line" style={{ background: "#f59e0b" }} />
          Pipeline
        </span>
      </div>

      {/* Subtle Attribution */}
      <div className={`globe-attribution ${inspectorOpen ? "shifted" : ""}`}>
        {basemap === "offline" ? "© Natural Earth" : "© Esri"} · © Copernicus S-1/S-2 · © Digitraffic · © CelesTrak · © Open-Meteo
      </div>
    </>
  );
}
