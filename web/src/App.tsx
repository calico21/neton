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
import type { FeatureCollection } from "geojson";
import worldAtlas from "world-atlas/countries-50m.json";
import { getEntityIcon, ICONS } from "./icons";
import type {
  AoiInfo,
  ArtifactResponse,
  BasemapMode,
  Bookmark,
  EntityItem,
  EventEntityLinkItem,
  EventItem,
  EventLinkItem,
  HealthResponse,
  ImageryLatestResponse,
  ImageryScene,
  Selection,
  SnapshotResponse,
  TrackItem,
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

const DEFAULT_VIEW = {
  longitude: -5.42,
  latitude: 36.12,
  zoom: 8.1,
  minZoom: 0.8,
  maxZoom: 14,
};

const OCEAN_SPHERE = {
  type: "Feature" as const,
  properties: {},
  geometry: {
    type: "Polygon" as const,
    coordinates: [
      [
        [-180, -85],
        [180, -85],
        [180, 85],
        [-180, 85],
        [-180, -85],
      ],
    ],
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
  "Puerto Pesquero",
]);

function toIsoInput(iso: string): string {
  return iso.slice(0, 19) + "Z";
}

function stepIso(iso: string, deltaMinutes: number): string {
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return new Date(dt.getTime() + deltaMinutes * 60_000).toISOString().slice(0, 19) + "Z";
}

function shortBookmarkLabel(bm: Bookmark): string {
  if (bm.id === "latest_usgs") return "2026-02-13 · USGS M4.0 Cortes";
  if (bm.id === "latest_gdelt") return bm.label.replace("GDELT", "· GDELT");
  if (bm.id === "latest_opensky") return bm.label.replace("OpenSky", "· OpenSky");
  return bm.label;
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
  const [s2Opacity, setS2Opacity] = useState<number>(0.65);
  const [railCollapsed, setRailCollapsed] = useState<boolean>(false);

  const [tV, setTV] = useState<string>("2026-12-27T09:04:43Z");
  const [tK, setTK] = useState<string>("2026-12-27T09:10:00Z");
  const [lockTk, setLockTk] = useState<boolean>(false);
  const [trackWindowMin, setTrackWindowMin] = useState<number>(30);
  const [eventWindowMode, setEventWindowMode] = useState<"all" | "1" | "7" | "30">("all");
  const [playing, setPlaying] = useState<boolean>(false);

  const [snapshot, setSnapshot] = useState<SnapshotResponse | null>(null);
  const [apiError, setApiError] = useState<string | null>(null);
  const [viewState, setViewState] = useState(DEFAULT_VIEW);
  const [selection, setSelection] = useState<Selection | null>(null);
  const [artifact, setArtifact] = useState<ArtifactResponse | null>(null);
  const [artifactError, setArtifactError] = useState<string | null>(null);
  const [copiedSha, setCopiedSha] = useState<boolean>(false);
  const [hoverInfo, setHoverInfo] = useState<{ x: number; y: number; text: string } | null>(null);

  const [layersEnabled, setLayersEnabled] = useState({
    infra: true,
    usgs: true,
    gdelt: true,
    firms: true,
    opensky: true,
    ais: true,
    infraArcs: true,
    eventArcs: true,
    aoiBox: true,
    h3Hex: false,
    uncertaintyRings: false, // Default OFF so Strait of Gibraltar stays crystal clear.
  });

  const toggleLayer = (key: keyof typeof layersEnabled) => {
    setLayersEnabled((prev) => ({ ...prev, [key]: !prev[key] }));
  };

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
        const latestBm =
          h.timeline_bookmarks.find((b) => b.id === "latest_opensky") ??
          h.timeline_bookmarks[h.timeline_bookmarks.length - 1];
        if (latestBm) {
          setTV(toIsoInput(latestBm.t_v));
          setTK(toIsoInput(latestBm.t_k));
        }
      })
      .catch((err: unknown) => {
        if (active) setApiError(`API bootstrap failed: ${String(err)}`);
      });
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    let active = true;
    const effectiveTk = lockTk ? tV : tK;
    const params = new URLSearchParams({ aoi_id: selectedAoi, t_k: effectiveTk, limit: "3" });
    fetch(`/api/imagery/latest?${params.toString()}`)
      .then((r) => (r.ok ? (r.json() as Promise<ImageryLatestResponse>) : null))
      .then((data) => {
        if (active && data) setS2Scene(data.latest);
      })
      .catch(() => {
        if (active) setS2Scene(null);
      });
    return () => {
      active = false;
    };
  }, [selectedAoi, tV, tK, lockTk]);

  const fetchSnapshot = useCallback(async () => {
    const effectiveTk = lockTk ? tV : tK;
    const params = new URLSearchParams({
      t_v: tV,
      t_k: effectiveTk,
      aoi_id: selectedAoi,
      track_window_min: String(trackWindowMin),
    });
    if (eventWindowMode === "all") {
      params.set("all_events_up_to_tv", "true");
    } else {
      params.set("event_window_days", eventWindowMode);
    }
    try {
      const resp = await fetch(`/api/snapshot?${params.toString()}`);
      if (!resp.ok) {
        const text = await resp.text();
        setApiError(`Snapshot HTTP ${resp.status}: ${text.slice(0, 180)}`);
        return;
      }
      const data = (await resp.json()) as SnapshotResponse;
      setApiError(null);
      setSnapshot(data);
    } catch (err: unknown) {
      setApiError(`Snapshot fetch failed: ${String(err)}`);
    }
  }, [tV, tK, lockTk, selectedAoi, trackWindowMin, eventWindowMode]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void fetchSnapshot();
    }, 100);
    return () => window.clearTimeout(timer);
  }, [fetchSnapshot]);

  useEffect(() => {
    if (!playing) return;
    const id = window.setInterval(() => {
      setTV((prev) => {
        const next = stepIso(prev, 5);
        if (lockTk) setTK(next);
        return next;
      });
    }, 1200);
    return () => window.clearInterval(id);
  }, [playing, lockTk]);

  const jumpToBookmark = (bm: Bookmark) => {
    setPlaying(false);
    setSelectedAoi(bm.aoi_id);
    setTV(toIsoInput(bm.t_v));
    setTK(toIsoInput(bm.t_k));
    setEventWindowMode("all");
  };

  const inspectArtifact = async (sha256: string | null, ev?: EventItem) => {
    if (!sha256) return;
    setArtifact(null);
    setArtifactError(null);
    setCopiedSha(false);
    const params = new URLSearchParams({ t_k: lockTk ? tV : tK });
    if (ev?.provenance_locator) {
      const loc = ev.provenance_locator;
      if (typeof loc.csv_row === "number") params.set("row_index", String(loc.csv_row));
      if (typeof loc.json_path === "string") {
        const match = /\[(\d+)\]/.exec(loc.json_path);
        if (match) params.set("feature_index", match[1]);
      }
    }
    try {
      const resp = await fetch(`/api/artifacts/${sha256}?${params.toString()}`);
      if (!resp.ok) {
        setArtifactError(`HTTP ${resp.status}: ${await resp.text()}`);
        return;
      }
      setArtifact((await resp.json()) as ArtifactResponse);
    } catch (err: unknown) {
      setArtifactError(String(err));
    }
  };

  const copyText = (text: string) => {
    void navigator.clipboard?.writeText(text).then(() => {
      setCopiedSha(true);
      window.setTimeout(() => setCopiedSha(false), 1500);
    });
  };

  const visibleEvents = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.events.filter((e) => {
      if (e.lat === null || e.lon === null) return false;
      if (e.source_id === "usgs_eq") return layersEnabled.usgs;
      if (e.source_id === "gdelt_events") return layersEnabled.gdelt;
      if (e.source_id === "nasa_firms") return layersEnabled.firms;
      return true;
    });
  }, [snapshot, layersEnabled]);

  const coarseEvents = useMemo(
    () =>
      visibleEvents.filter(
        (e) => e.geo_precision === "country" || e.geo_precision === "admin1"
      ),
    [visibleEvents]
  );

  const visibleTracks = useMemo(() => {
    if (!snapshot) return [];
    return snapshot.tracks.filter((tr) =>
      tr.kind === "aircraft" ? layersEnabled.opensky : layersEnabled.ais
    );
  }, [snapshot, layersEnabled]);

  const h3Counts = useMemo(() => {
    const map = new Map<string, number>();
    if (!snapshot) return [];
    for (const e of visibleEvents) {
      if (e.h3_r5) map.set(e.h3_r5, (map.get(e.h3_r5) ?? 0) + 1);
    }
    for (const tr of visibleTracks) {
      if (tr.h3_r5) map.set(tr.h3_r5, (map.get(tr.h3_r5) ?? 0) + 1);
    }
    return Array.from(map.entries()).map(([hex, count]) => ({ hex, count }));
  }, [snapshot, visibleEvents, visibleTracks]);

  const aoiBoxFeature = useMemo(() => {
    const aoi = aois.find((a) => a.aoi_id === selectedAoi);
    if (!aoi) return null;
    const [minLon, minLat, maxLon, maxLat] = aoi.bbox;
    return {
      type: "Feature" as const,
      properties: { name: aoi.name },
      geometry: {
        type: "Polygon" as const,
        coordinates: [
          [
            [minLon, minLat],
            [maxLon, minLat],
            [maxLon, maxLat],
            [minLon, maxLat],
            [minLon, minLat],
          ],
        ],
      },
    };
  }, [aois, selectedAoi]);

  const globeView = useMemo(() => new GlobeView({ id: "globe", resolution: 10 }), []);

  const deckLayers = useMemo<LayersList>(() => {
    const out: LayersList = [];

    // 1. Basemap: real satellite imagery or dark tiles on GlobeView, or offline local vectors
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
            const { boundingBox } = props.tile;
            const [[west, south], [east, north]] = boundingBox;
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
            id: `basemap-labels-${basemap}`,
            data: labelsUrl,
            minZoom: 0,
            maxZoom: 16,
            tileSize: 256,
            opacity: basemap === "satellite" ? 0.8 : 0.72,
            renderSubLayers: (props) => {
              const { boundingBox } = props.tile;
              const [[west, south], [east, north]] = boundingBox;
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
          id: "offline-ocean",
          data: OCEAN_SPHERE,
          filled: true,
          stroked: false,
          getFillColor: [6, 14, 24, 255],
          pickable: false,
        }),
        new GeoJsonLayer({
          id: "offline-land",
          data: COUNTRIES_GEOJSON,
          filled: true,
          stroked: true,
          getFillColor: [18, 29, 42, 255],
          getLineColor: [68, 104, 138, 200],
          lineWidthMinPixels: 1,
          pickable: false,
        })
      );
    }

    // 2. Real latest Sentinel-2 L2A AOI true-color overlay
    if (s2Enabled && s2Scene) {
      const effectiveTk = lockTk ? tV : tK;
      const imgUrl = `/api/imagery/${s2Scene.artifact_id}/image?t_k=${encodeURIComponent(effectiveTk)}`;
      out.push(
        new BitmapLayer({
          id: `s2-overlay-${s2Scene.scene_id}`,
          image: imgUrl,
          bounds: s2Scene.bbox,
          opacity: s2Opacity,
          pickable: false,
        })
      );
    }

    // 3. AOI Bounding Box
    if (layersEnabled.aoiBox && aoiBoxFeature) {
      out.push(
        new GeoJsonLayer({
          id: "aoi-box",
          data: aoiBoxFeature,
          filled: false,
          stroked: true,
          getLineColor: [56, 189, 248, 200],
          lineWidthMinPixels: 1.5,
          pickable: false,
        })
      );
    }

    // 4. Optional H3 r5 Density Hexagons
    if (layersEnabled.h3Hex && h3Counts.length > 0) {
      out.push(
        new H3HexagonLayer<{ hex: string; count: number }>({
          id: "h3-density",
          data: h3Counts,
          getHexagon: (d) => d.hex,
          getFillColor: (d) => [56, 189, 248, Math.min(150, 35 + d.count * 22)],
          getLineColor: [56, 189, 248, 180],
          lineWidthMinPixels: 1,
          extruded: false,
          pickable: false,
        })
      );
    }

    // 5. Coarse Geo Precision Uncertainty Rings (DEFAULT OFF, outline-only)
    if (layersEnabled.uncertaintyRings && coarseEvents.length > 0) {
      out.push(
        new ScatterplotLayer<EventItem>({
          id: "event-uncertainty-rings",
          data: coarseEvents,
          getPosition: (d) => [d.lon as number, d.lat as number],
          getRadius: (d) => Math.min(d.geo_radius_m ?? 75_000, 120_000),
          filled: false,
          stroked: true,
          getLineColor: [245, 158, 11, 150],
          lineWidthMinPixels: 1.5,
          pickable: false,
        })
      );
    }

    // 6. Sleek grounded typed arcs (height 0.09-0.12)
    if (layersEnabled.infraArcs && snapshot) {
      out.push(
        new ArcLayer<EventEntityLinkItem>({
          id: "infra-arcs",
          data: snapshot.event_entity_links,
          getSourcePosition: (d) => d.src_pos,
          getTargetPosition: (d) => d.dst_pos,
          getSourceColor: [244, 63, 94, 225],
          getTargetColor: [56, 189, 248, 225],
          getWidth: (d) => Math.max(1.5, d.score * 3.5),
          getHeight: 0.1,
          pickable: true,
          onClick: (info: PickingInfo<EventEntityLinkItem>) => {
            if (info.object) {
              setSelection({ kind: "entity_link", data: info.object });
              setArtifact(null);
            }
          },
          onHover: (info: PickingInfo<EventEntityLinkItem>) => {
            if (!info.object) {
              setHoverInfo(null);
              return;
            }
            const distKm =
              typeof info.object.evidence.haversine_m === "number"
                ? `${(info.object.evidence.haversine_m / 1000).toFixed(2)} km`
                : "n/a";
            setHoverInfo({
              x: info.x,
              y: info.y,
              text: `${info.object.relation_type}\n→ ${info.object.entity_name} [${info.object.entity_type}]\nscore=${info.object.score.toFixed(2)} · dist=${distKm}`,
            });
          },
        })
      );
    }

    if (layersEnabled.eventArcs && snapshot) {
      out.push(
        new ArcLayer<EventLinkItem>({
          id: "event-arcs",
          data: snapshot.event_links,
          getSourcePosition: (d) => d.src_pos,
          getTargetPosition: (d) => d.dst_pos,
          getSourceColor: [245, 158, 11, 220],
          getTargetColor: [251, 191, 36, 160],
          getWidth: 2,
          getHeight: 0.12,
          pickable: true,
          onClick: (info: PickingInfo<EventLinkItem>) => {
            if (info.object) {
              setSelection({ kind: "event_link", data: info.object });
              setArtifact(null);
            }
          },
          onHover: (info: PickingInfo<EventLinkItem>) => {
            setHoverInfo(
              info.object
                ? {
                    x: info.x,
                    y: info.y,
                    text: `${info.object.relation_type}\nscore=${info.object.score.toFixed(2)} · ${info.object.method_version}`,
                  }
                : null
            );
          },
        })
      );
    }

    // 7. Static OSM Infrastructure (IconLayer + zoom-aware labels)
    if (layersEnabled.infra && snapshot) {
      out.push(
        new IconLayer<EntityItem>({
          id: "osm-infra-icons",
          data: snapshot.entities,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => getEntityIcon(d.entity_type),
          sizeScale: 1,
          getSize: (d) => (MAJOR_NODE_NAMES.has(d.name) ? 24 : 18),
          sizeMinPixels: 14,
          sizeMaxPixels: 28,
          pickable: true,
          onClick: (info: PickingInfo<EntityItem>) => {
            if (info.object) {
              setSelection({ kind: "entity", data: info.object });
              setArtifact(null);
            }
          },
          onHover: (info: PickingInfo<EntityItem>) => {
            setHoverInfo(
              info.object
                ? {
                    x: info.x,
                    y: info.y,
                    text: `${info.object.name}\n${info.object.entity_type.toUpperCase()} · ${info.object.lat.toFixed(3)}, ${info.object.lon.toFixed(3)}`,
                  }
                : null
            );
          },
        })
      );

      const labeledInfra = snapshot.entities.filter((e) =>
        viewState.zoom >= 9.2 ? true : MAJOR_NODE_NAMES.has(e.name)
      );
      if (viewState.zoom >= 6.8 && labeledInfra.length > 0) {
        out.push(
          new TextLayer<EntityItem>({
            id: "osm-infra-labels",
            data: labeledInfra,
            getPosition: (d) => [d.lon, d.lat],
            getText: (d) => d.name.replace("Port of ", "").replace(" International Airport", " Intl"),
            getSize: 10.5,
            getColor: [216, 232, 248, 225],
            getBackgroundColor: [4, 10, 18, 170],
            background: true,
            backgroundPadding: [3, 1],
            getPixelOffset: [0, 18],
            fontFamily: "ui-monospace, monospace",
            pickable: false,
          })
        );
      }
    }

    // 8. World Events (IconLayer + labels)
    if (visibleEvents.length > 0) {
      out.push(
        new IconLayer<EventItem>({
          id: "world-events-icons",
          data: visibleEvents,
          getPosition: (d) => [d.lon as number, d.lat as number],
          getIcon: (d) => {
            if (d.source_id === "usgs_eq") return ICONS.earthquake;
            if (d.source_id === "nasa_firms") return ICONS.thermal;
            return ICONS.news;
          },
          getSize: (d) => (d.source_id === "usgs_eq" ? 30 : 24),
          sizeMinPixels: 20,
          sizeMaxPixels: 38,
          pickable: true,
          onClick: (info: PickingInfo<EventItem>) => {
            if (info.object) {
              setSelection({ kind: "event", data: info.object });
              setArtifact(null);
            }
          },
          onHover: (info: PickingInfo<EventItem>) => {
            setHoverInfo(
              info.object
                ? {
                    x: info.x,
                    y: info.y,
                    text: `${info.object.source_id.toUpperCase()} [${info.object.geo_precision}]\n${info.object.summary ?? info.object.logical_key}\n${info.object.event_time.slice(0, 19)}Z`,
                  }
                : null
            );
          },
        })
      );

      if (viewState.zoom >= 6.5) {
        // Show distinct USGS titles and 1 representative label per GDELT cluster location.
        const eventLabels = visibleEvents.filter((e, idx, arr) => {
          if (e.source_id !== "gdelt_events") return true;
          return arr.findIndex((o) => o.source_id === "gdelt_events" && o.lat === e.lat && o.lon === e.lon) === idx;
        });
        out.push(
          new TextLayer<EventItem>({
            id: "event-labels",
            data: eventLabels,
            getPosition: (d) => [d.lon as number, d.lat as number],
            getText: (d) => {
              if (d.source_id === "usgs_eq") return (d.summary ?? "EQ").slice(0, 22);
              if (d.source_id === "gdelt_events") {
                const count = visibleEvents.filter((o) => o.source_id === "gdelt_events" && o.lat === d.lat && o.lon === d.lon).length;
                return count > 1 ? `GDELT cluster (${count})` : "GDELT";
              }
              return d.event_type;
            },
            getSize: 10.5,
            getColor: [255, 232, 178, 240],
            getBackgroundColor: [18, 10, 6, 190],
            background: true,
            backgroundPadding: [4, 2],
            getPixelOffset: [0, -22],
            fontFamily: "ui-monospace, monospace",
            pickable: false,
          })
        );
      }
    }

    // 9. Oriented Transponder Tracks + Trails
    if (visibleTracks.length > 0) {
      const trails = visibleTracks.filter((tr) => tr.trail.length >= 2);
      if (trails.length > 0) {
        out.push(
          new PathLayer<TrackItem>({
            id: "track-trails",
            data: trails,
            getPath: (d) => d.trail,
            getColor: (d) => (d.kind === "aircraft" ? [16, 185, 129, 210] : [56, 189, 248, 210]),
            widthMinPixels: 2.2,
            pickable: false,
          })
        );
      }
      out.push(
        new IconLayer<TrackItem>({
          id: "live-tracks-icons",
          data: visibleTracks,
          getPosition: (d) => [d.lon, d.lat],
          getIcon: (d) => {
            if (d.kind === "vessel") return ICONS.vessel;
            return d.squawk && EMERGENCY_SQUAWKS.has(d.squawk)
              ? ICONS.aircraftAlert
              : ICONS.aircraftNormal;
          },
          getAngle: (d) => -d.heading_deg,
          getSize: 26,
          sizeMinPixels: 18,
          sizeMaxPixels: 32,
          pickable: true,
          onClick: (info: PickingInfo<TrackItem>) => {
            if (info.object) {
              setSelection({ kind: "track", data: info.object });
              setArtifact(null);
            }
          },
          onHover: (info: PickingInfo<TrackItem>) => {
            if (!info.object) {
              setHoverInfo(null);
              return;
            }
            const spd =
              info.object.kind === "aircraft"
                ? `${Math.round(info.object.velocity * 1.94384)} kt`
                : `${info.object.velocity.toFixed(1)} kn`;
            setHoverInfo({
              x: info.x,
              y: info.y,
              text: `${info.object.label} (${info.object.track_id})\n${info.object.kind === "aircraft" ? formatFlightLevel(info.object.altitude_m) : "SEA"} · ${spd} · hdg ${Math.round(info.object.heading_deg)}°\n${info.object.event_time.slice(11, 19)}Z`,
            });
          },
        })
      );

      if (viewState.zoom >= 6.8) {
        out.push(
          new TextLayer<TrackItem>({
            id: "track-labels",
            data: visibleTracks,
            getPosition: (d) => [d.lon, d.lat],
            getText: (d) =>
              d.kind === "aircraft"
                ? `${d.label} ${formatFlightLevel(d.altitude_m)}`
                : d.label,
            getSize: 10,
            getColor: [167, 243, 208, 245],
            getBackgroundColor: [4, 20, 14, 185],
            background: true,
            backgroundPadding: [3, 1],
            getPixelOffset: [0, -18],
            fontFamily: "ui-monospace, monospace",
            pickable: false,
          })
        );
      }
    }

    return out;
  }, [
    basemap,
    showLabelsOverlay,
    s2Enabled,
    s2Scene,
    s2Opacity,
    lockTk,
    tV,
    tK,
    layersEnabled,
    aoiBoxFeature,
    h3Counts,
    coarseEvents,
    visibleEvents,
    visibleTracks,
    snapshot,
    viewState.zoom,
  ]);

  const counts = snapshot?.meta.counts ?? {};
  const usgsCount = snapshot?.events.filter((e) => e.source_id === "usgs_eq").length ?? 0;
  const gdeltCount = snapshot?.events.filter((e) => e.source_id === "gdelt_events").length ?? 0;
  const firmsCount = snapshot?.events.filter((e) => e.source_id === "nasa_firms").length ?? 0;
  const openskyCount = snapshot?.tracks.filter((t) => t.kind === "aircraft").length ?? 0;
  const aisCount = snapshot?.tracks.filter((t) => t.kind === "vessel").length ?? 0;

  const activeCluster = useMemo(() => {
    if (!selection || selection.kind !== "event" || !snapshot) return null;
    return (
      snapshot.clusters.find(
        (c) =>
          c.representative_event_id === selection.data.id ||
          c.member_keys.includes(selection.data.logical_key)
      ) ?? null
    );
  }, [selection, snapshot]);

  const eventEntityRels = useMemo(() => {
    if (!selection || selection.kind !== "event" || !snapshot) return [];
    return snapshot.event_entity_links.filter((l) => l.event_id === selection.data.id);
  }, [selection, snapshot]);

  const entityEventRels = useMemo(() => {
    if (!selection || selection.kind !== "entity" || !snapshot) return [];
    return snapshot.event_entity_links.filter((l) => l.entity_id === selection.data.entity_id);
  }, [selection, snapshot]);

  const jumpToEntity = (entityId: string) => {
    const ent = snapshot?.entities.find((e) => e.entity_id === entityId);
    if (!ent) return;
    setSelection({ kind: "entity", data: ent });
    setArtifact(null);
    setViewState((prev) => ({ ...prev, longitude: ent.lon, latitude: ent.lat, zoom: Math.max(prev.zoom, 9.2) }));
  };

  const jumpToEvent = (eventId: string) => {
    const ev = snapshot?.events.find((e) => e.id === eventId);
    if (!ev) return;
    setSelection({ kind: "event", data: ev });
    setArtifact(null);
    if (ev.lon !== null && ev.lat !== null) {
      setViewState((prev) => ({ ...prev, longitude: ev.lon as number, latitude: ev.lat as number, zoom: Math.max(prev.zoom, 8.8) }));
    }
  };

  return (
    <div className="app-shell">
      <div className="globe-container">
        <DeckGL
          views={globeView}
          viewState={viewState}
          onViewStateChange={({ viewState: next }: { viewState: unknown }) =>
            setViewState(next as typeof DEFAULT_VIEW)
          }
          controller={true}
          layers={deckLayers}
        />
      </div>

      {/* Top HUD Bar */}
      <div className="hud-top">
        <div className="hud-pill">
          <span className="dot-live" />
          <strong>NETON</strong>
          <span>{selectedAoi}</span>
        </div>
        <div className="hud-pill">
          <span>{basemap.toUpperCase()}</span>
          {s2Scene && (
            <span>
              · S-2 {s2Scene.acquisition_time.slice(0, 10)} ({s2Scene.cloud_cover_pct?.toFixed(1) ?? "?"}%)
            </span>
          )}
        </div>
        <div className="hud-pill">
          <span>ENT {counts.entities ?? 0}</span>
          <span>EVT {counts.events ?? 0}</span>
          <span>TRK {counts.tracks ?? 0}</span>
          <span>ARC {(counts.event_links ?? 0) + (counts.event_entity_links ?? 0)}</span>
          <span>{snapshot ? `${snapshot.meta.query_ms}ms` : "..."}</span>
        </div>
        {apiError && <div className="hud-pill error-banner">{apiError}</div>}
      </div>

      {/* Camera Zoom Controls */}
      <div className="camera-controls">
        <button
          className="cam-btn"
          title="Zoom in"
          onClick={() => setViewState((v) => ({ ...v, zoom: Math.min(v.maxZoom, v.zoom + 0.8) }))}
        >
          +
        </button>
        <button
          className="cam-btn"
          title="Zoom out"
          onClick={() => setViewState((v) => ({ ...v, zoom: Math.max(v.minZoom, v.zoom - 0.8) }))}
        >
          −
        </button>
        <button
          className="cam-btn"
          title="Reset Gibraltar"
          onClick={() => setViewState(DEFAULT_VIEW)}
        >
          ⌖
        </button>
      </div>

      {/* Left Control Rail */}
      <aside className={`left-rail ${railCollapsed ? "collapsed" : ""}`}>
        <div className="rail-header">
          <span className="section-title" style={{ margin: 0 }}>
            {railCollapsed ? "Controls" : "Basemap & Layers"}
          </span>
          <button
            className="btn btn-compact"
            onClick={() => setRailCollapsed((c) => !c)}
          >
            {railCollapsed ? "▸" : "◂"}
          </button>
        </div>

        {!railCollapsed && (
          <>
            <div>
              <div className="segmented">
                {(["satellite", "dark", "offline"] as const).map((mode) => (
                  <button
                    key={mode}
                    className={`seg-btn ${basemap === mode ? "active" : ""}`}
                    onClick={() => setBasemap(mode)}
                  >
                    {mode === "satellite" ? "Satellite" : mode === "dark" ? "Dark" : "Offline"}
                  </button>
                ))}
              </div>
              {basemap !== "offline" && (
                <label className="layer-row" style={{ marginTop: 4, fontSize: 11 }}>
                  <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    <input
                      type="checkbox"
                      checked={showLabelsOverlay}
                      onChange={(e) => setShowLabelsOverlay(e.target.checked)}
                    />
                    Place &amp; Border Labels
                  </span>
                </label>
              )}
            </div>

            <div className="imagery-card">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <span className="section-title" style={{ margin: 0 }}>Sentinel-2 L2A</span>
                {s2Scene && (
                  <input
                    type="checkbox"
                    checked={s2Enabled}
                    onChange={(e) => setS2Enabled(e.target.checked)}
                  />
                )}
              </div>
              {s2Scene ? (
                <>
                  <div style={{ fontFamily: "var(--mono)", fontSize: 10, color: "var(--muted)" }}>
                    {s2Scene.platform.toUpperCase()} · {s2Scene.acquisition_time.slice(0, 16).replace("T", " ")}Z
                    <br />
                    Cloud: {s2Scene.cloud_cover_pct?.toFixed(2) ?? "?"}% · {(s2Scene.byte_size / 1024).toFixed(1)} KB
                  </div>
                  <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 10 }}>
                    <span>Opacity</span>
                    <input
                      type="range"
                      min={0}
                      max={100}
                      value={Math.round(s2Opacity * 100)}
                      onChange={(e) => setS2Opacity(Number(e.target.value) / 100)}
                      style={{ flex: 1 }}
                    />
                    <span>{Math.round(s2Opacity * 100)}%</span>
                  </label>
                </>
              ) : (
                <div style={{ fontSize: 10, color: "var(--muted)" }}>
                  No scene yet — run <code>make ingest-sentinel2</code>
                </div>
              )}
            </div>

            <div>
              <h3 className="section-title">Layers</h3>
              {(
                [
                  ["infra", "OSM Infrastructure", ICONS.port.url, counts.entities ?? 0],
                  ["usgs", "USGS Earthquakes", ICONS.earthquake.url, usgsCount],
                  ["gdelt", "GDELT Incidents", ICONS.news.url, gdeltCount],
                  ["opensky", "OpenSky ADS-B", ICONS.aircraftNormal.url, openskyCount],
                  ["ais", "AIS Maritime", ICONS.vessel.url, aisCount],
                  ["firms", "FIRMS Thermal", ICONS.thermal.url, firmsCount],
                  ["infraArcs", "Infra Exposure Arcs", null, counts.event_entity_links ?? 0],
                  ["eventArcs", "Cluster/Cooc Arcs", null, counts.event_links ?? 0],
                  ["uncertaintyRings", "Coarse Geo Rings", null, coarseEvents.length],
                  ["h3Hex", "H3 r5 Density", null, h3Counts.length],
                  ["aoiBox", "AOI Boundary", null, 1],
                ] as const
              ).map(([key, label, iconUrl, cnt]) => (
                <div key={key} className="layer-row" onClick={() => toggleLayer(key)}>
                  <label onClick={(e) => e.stopPropagation()}>
                    <input
                      type="checkbox"
                      checked={layersEnabled[key]}
                      onChange={() => toggleLayer(key)}
                    />
                    {iconUrl ? (
                      <img src={iconUrl} alt="" className="layer-icon" />
                    ) : (
                      <span
                        className="legend-line"
                        style={{
                          width: 12,
                          background:
                            key === "infraArcs"
                              ? "#f43f5e"
                              : key === "eventArcs" || key === "uncertaintyRings"
                                ? "#f59e0b"
                                : "#38bdf8",
                        }}
                      />
                    )}
                    <span>{label}</span>
                  </label>
                  <span className="count-pill">{cnt}</span>
                </div>
              ))}
            </div>

            <div>
              <h3 className="section-title">Data Bookmarks</h3>
              <div className="bookmark-list">
                <button className="btn" onClick={() => setViewState(DEFAULT_VIEW)}>
                  ⌖ Strait of Gibraltar
                </button>
                {(health?.timeline_bookmarks ?? []).map((bm) => (
                  <button key={bm.id} className="btn" onClick={() => jumpToBookmark(bm)}>
                    {shortBookmarkLabel(bm)}
                  </button>
                ))}
              </div>
            </div>

            <div className="status-note">
              <div>AIS: {health?.silver_row_counts?.ais_positions ?? 0} rows {!(health?.silver_row_counts?.ais_positions) ? "(env key)" : ""}</div>
              <div>FIRMS: {health?.source_counts?.nasa_firms ?? 0} rows {!(health?.source_counts?.nasa_firms) ? "(env key)" : ""}</div>
              <div>Window: {snapshot?.meta.event_window_mode ?? "..."}</div>
            </div>
          </>
        )}
      </aside>

      {/* Bottom-Left Symbology Legend */}
      <div className="legend-box">
        <span className="legend-item"><img src={ICONS.aircraftNormal.url} alt="" className="legend-icon" />Aircraft</span>
        <span className="legend-item"><img src={ICONS.vessel.url} alt="" className="legend-icon" />Vessel</span>
        <span className="legend-item"><img src={ICONS.port.url} alt="" className="legend-icon" />Port</span>
        <span className="legend-item"><img src={ICONS.airport.url} alt="" className="legend-icon" />Airport</span>
        <span className="legend-item"><img src={ICONS.power_plant.url} alt="" className="legend-icon" />Power</span>
        <span className="legend-item"><img src={ICONS.refinery.url} alt="" className="legend-icon" />Refinery</span>
        <span className="legend-item"><img src={ICONS.earthquake.url} alt="" className="legend-icon" />Quake</span>
        <span className="legend-item"><img src={ICONS.news.url} alt="" className="legend-icon" />GDELT</span>
        <span className="legend-item"><span className="legend-line" style={{ background: "#f43f5e" }} />Infra Arc</span>
        <span className="legend-item"><span className="legend-line" style={{ background: "#f59e0b" }} />Cluster Arc</span>
      </div>

      {/* Required Basemap Attribution */}
      <div className="attribution">
        {basemap === "satellite" && "Tiles © Esri World Imagery · Labels © Esri · EO © Copernicus Sentinel-2"}
        {basemap === "dark" && "Tiles © CARTO / OpenStreetMap · EO © Copernicus Sentinel-2"}
        {basemap === "offline" && "Offline Vectors © Natural Earth / world-atlas · EO © Copernicus Sentinel-2"}
      </div>

      {/* Right Provenance & Relation Inspector */}
      {selection && (
        <aside className="right-drawer">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <h3 className="section-title" style={{ margin: 0 }}>
              Inspector · {selection.kind}
            </h3>
            <button className="btn btn-compact" onClick={() => setSelection(null)}>
              ✕
            </button>
          </div>

          {selection.kind === "event" && (
            <>
              <div className="card">
                <div className="section-title">Identity &amp; Position</div>
                <table className="kv-table">
                  <tbody>
                    <tr><td>key</td><td>{selection.data.logical_key}</td></tr>
                    <tr><td>source</td><td>{selection.data.source_id} ({selection.data.event_type})</td></tr>
                    <tr><td>summary</td><td>{selection.data.summary ?? "—"}</td></tr>
                    <tr><td>precision</td><td>{selection.data.geo_precision} ({selection.data.lat?.toFixed(4)}, {selection.data.lon?.toFixed(4)})</td></tr>
                    <tr><td>h3_r5</td><td>{selection.data.h3_r5 ?? "—"}</td></tr>
                  </tbody>
                </table>
              </div>

              <div className="card">
                <div className="section-title">Bitemporal Timestamps</div>
                <table className="kv-table">
                  <tbody>
                    <tr><td>T_v event</td><td>{selection.data.event_time} ({selection.data.time_precision})</td></tr>
                    <tr><td>src_time</td><td>{selection.data.source_event_time ?? "—"}</td></tr>
                    <tr><td>T_k ingest</td><td>{selection.data.ingested_at} (v{selection.data.revision_no})</td></tr>
                  </tbody>
                </table>
              </div>

              {activeCluster && (
                <div className="card">
                  <div className="section-title">Anti-Echo Cluster</div>
                  <table className="kv-table">
                    <tbody>
                      <tr><td>members</td><td>{activeCluster.member_count}</td></tr>
                      <tr><td>domains</td><td>{activeCluster.unique_source_count} ({activeCluster.domains.join(", ")})</td></tr>
                      <tr><td>method</td><td>{activeCluster.method_version}</td></tr>
                    </tbody>
                  </table>
                </div>
              )}

              {eventEntityRels.length > 0 && (
                <div className="card">
                  <div className="section-title">Connected Infrastructure ({eventEntityRels.length})</div>
                  {eventEntityRels.map((rel) => (
                    <div
                      key={rel.id}
                      className="rel-item"
                      onClick={() => jumpToEntity(rel.entity_id)}
                    >
                      <span>{rel.entity_name}</span>
                      <span style={{ color: "var(--muted)" }}>
                        {typeof rel.evidence.haversine_m === "number"
                          ? `${(rel.evidence.haversine_m / 1000).toFixed(1)}km`
                          : ""}{" "}
                        · {rel.score.toFixed(2)} →
                      </span>
                    </div>
                  ))}
                </div>
              )}

              <button
                className="btn btn-active"
                onClick={() => void inspectArtifact(selection.data.artifact_id, selection.data)}
              >
                Load Raw Bronze Provenance
              </button>
            </>
          )}

          {selection.kind === "entity" && (
            <>
              <div className="card">
                <table className="kv-table">
                  <tbody>
                    <tr><td>name</td><td>{selection.data.name}</td></tr>
                    <tr><td>type</td><td>{selection.data.entity_type}</td></tr>
                    <tr><td>coords</td><td>{selection.data.lat.toFixed(4)}, {selection.data.lon.toFixed(4)}</td></tr>
                    <tr><td>h3_r5</td><td>{selection.data.h3_r5 ?? "—"}</td></tr>
                    <tr><td>ids</td><td>{selection.data.identifiers.map((i) => `${i.scheme}:${i.value}`).join(", ")}</td></tr>
                  </tbody>
                </table>
              </div>
              {entityEventRels.length > 0 && (
                <div className="card">
                  <div className="section-title">Linked Events ({entityEventRels.length})</div>
                  {entityEventRels.map((rel) => (
                    <div
                      key={rel.id}
                      className="rel-item"
                      onClick={() => jumpToEvent(rel.event_id)}
                    >
                      <span>{rel.logical_key}</span>
                      <span style={{ color: "var(--muted)" }}>{rel.relation_type} →</span>
                    </div>
                  ))}
                </div>
              )}
              {selection.data.artifact_id && (
                <button
                  className="btn btn-active"
                  onClick={() => void inspectArtifact(selection.data.artifact_id)}
                >
                  Load Raw Bronze Provenance
                </button>
              )}
            </>
          )}

          {selection.kind === "track" && (
            <>
              <div className="card">
                <table className="kv-table">
                  <tbody>
                    <tr><td>id</td><td>{selection.data.track_id}</td></tr>
                    <tr><td>label</td><td>{selection.data.label}</td></tr>
                    <tr><td>kind</td><td>{selection.data.kind}</td></tr>
                    <tr><td>coords</td><td>{selection.data.lat.toFixed(4)}, {selection.data.lon.toFixed(4)}</td></tr>
                    <tr><td>alt</td><td>{selection.data.kind === "aircraft" ? formatFlightLevel(selection.data.altitude_m) : "SEA"}</td></tr>
                    <tr><td>speed</td><td>{selection.data.kind === "aircraft" ? `${Math.round(selection.data.velocity * 1.94384)} kt` : `${selection.data.velocity.toFixed(1)} kn`}</td></tr>
                    <tr><td>heading</td><td>{Math.round(selection.data.heading_deg)}°</td></tr>
                    <tr><td>squawk</td><td>{selection.data.squawk ?? "—"}</td></tr>
                    <tr><td>event_time</td><td>{selection.data.event_time}</td></tr>
                    <tr><td>ingested_at</td><td>{selection.data.ingested_at}</td></tr>
                  </tbody>
                </table>
              </div>
              <button
                className="btn btn-active"
                onClick={() => void inspectArtifact(selection.data.artifact_id)}
              >
                Load Raw Bronze Provenance
              </button>
            </>
          )}

          {selection.kind === "entity_link" && (
            <div className="card">
              <div className="section-title">Infrastructure Exposure Arc</div>
              <table className="kv-table">
                <tbody>
                  <tr><td>relation</td><td>{selection.data.relation_type}</td></tr>
                  <tr><td>entity</td><td>{selection.data.entity_name}</td></tr>
                  <tr><td>score</td><td>{selection.data.score.toFixed(3)}</td></tr>
                  <tr><td>ring_k</td><td>{String(selection.data.evidence.ring_k ?? "—")}</td></tr>
                  <tr><td>haversine_m</td><td>{String(selection.data.evidence.haversine_m ?? "—")}</td></tr>
                  <tr><td>method</td><td>{selection.data.method_version}</td></tr>
                </tbody>
              </table>
              <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
                <button className="btn" onClick={() => jumpToEvent(selection.data.event_id)}>
                  Jump → Event
                </button>
                <button className="btn" onClick={() => jumpToEntity(selection.data.entity_id)}>
                  Jump → Entity
                </button>
              </div>
            </div>
          )}

          {selection.kind === "event_link" && (
            <div className="card">
              <div className="section-title">Event Relation Arc</div>
              <table className="kv-table">
                <tbody>
                  <tr><td>relation</td><td>{selection.data.relation_type}</td></tr>
                  <tr><td>score</td><td>{selection.data.score.toFixed(3)}</td></tr>
                  <tr><td>method</td><td>{selection.data.method_version}</td></tr>
                  <tr><td>evidence</td><td>{JSON.stringify(selection.data.evidence)}</td></tr>
                </tbody>
              </table>
              <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
                <button className="btn" onClick={() => jumpToEvent(selection.data.src_event_id)}>
                  Jump → Source
                </button>
                <button className="btn" onClick={() => jumpToEvent(selection.data.dst_event_id)}>
                  Jump → Target
                </button>
              </div>
            </div>
          )}

          {artifactError && <div className="error-banner">{artifactError}</div>}
          {artifact && (
            <div className="card">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 6 }}>
                <span className="section-title" style={{ margin: 0 }}>
                  Bronze {artifact.artifact_id.slice(0, 12)} ({artifact.raw_size_bytes} B)
                </span>
                <button className="btn btn-compact" onClick={() => copyText(artifact.artifact_id)}>
                  {copiedSha ? "Copied" : "Copy SHA"}
                </button>
              </div>
              <pre className="raw-pre">{artifact.snippet}</pre>
            </div>
          )}
        </aside>
      )}

      {/* Bottom Dual-Time Scrubber */}
      <footer className="bottom-bar">
        <div className="time-row">
          <div className="time-group">
            <span>T_v</span>
            <input
              className="time-input"
              value={tV}
              onChange={(e) => {
                setTV(e.target.value);
                if (lockTk) setTK(e.target.value);
              }}
              size={21}
            />
            <button className="btn btn-compact" onClick={() => setTV((p) => stepIso(p, -15))}>-15m</button>
            <button className="btn btn-compact" onClick={() => setTV((p) => stepIso(p, 15))}>+15m</button>
          </div>

          <div className="time-group">
            <span>T_k</span>
            <input
              className="time-input"
              value={lockTk ? tV : tK}
              disabled={lockTk}
              onChange={(e) => setTK(e.target.value)}
              size={21}
            />
            <label style={{ display: "flex", alignItems: "center", gap: 4 }}>
              <input
                type="checkbox"
                checked={lockTk}
                onChange={(e) => {
                  setLockTk(e.target.checked);
                  if (e.target.checked) setTK(tV);
                }}
              />
              Lock T_k=T_v
            </label>
          </div>

          <button className="btn btn-active btn-compact" onClick={() => setPlaying((p) => !p)}>
            {playing ? "Pause" : "Play"}
          </button>
          <button
            className="btn btn-compact"
            onClick={() => {
              const now = new Date().toISOString().slice(0, 19) + "Z";
              setTV(now);
              setTK(now);
            }}
          >
            Now
          </button>
        </div>

        <div className="time-row">
          <div className="time-group">
            <span>Track window</span>
            <select
              className="select-input"
              value={trackWindowMin}
              onChange={(e) => setTrackWindowMin(Number(e.target.value))}
            >
              <option value={5}>5m</option>
              <option value={30}>30m</option>
              <option value={120}>2h</option>
              <option value={1440}>24h</option>
            </select>
          </div>
          <div className="time-group">
            <span>Event window</span>
            <select
              className="select-input"
              value={eventWindowMode}
              onChange={(e) => setEventWindowMode(e.target.value as "all" | "1" | "7" | "30")}
            >
              <option value="all">All ≤ T_v</option>
              <option value="1">24h</option>
              <option value="7">7d</option>
              <option value="30">30d</option>
            </select>
          </div>
          <div className="time-group" style={{ marginLeft: "auto", color: "var(--muted)" }}>
            <span>Coarse rings: {coarseEvents.length}</span>
            <span>·</span>
            <span>Zoom: {viewState.zoom.toFixed(1)}</span>
          </div>
        </div>
      </footer>

      {hoverInfo && (
        <div className="tooltip-box" style={{ left: hoverInfo.x + 14, top: hoverInfo.y + 14 }}>
          {hoverInfo.text}
        </div>
      )}
    </div>
  );
}
