import { useCallback, useEffect, useMemo, useState } from "react";
import { DeckGL } from "@deck.gl/react";
import { GlobeView } from "@deck.gl/core";
import type { LayersList, PickingInfo } from "@deck.gl/core";
import { ArcLayer, GeoJsonLayer, PathLayer, ScatterplotLayer } from "@deck.gl/layers";
import { H3HexagonLayer } from "@deck.gl/geo-layers";
import { feature } from "topojson-client";
import type { Topology, GeometryCollection } from "topojson-specification";
import type { FeatureCollection } from "geojson";
import worldAtlas from "world-atlas/countries-50m.json";
import type {
  AoiInfo,
  ArtifactResponse,
  Bookmark,
  EntityItem,
  EventEntityLinkItem,
  EventItem,
  EventLinkItem,
  HealthResponse,
  Selection,
  SnapshotResponse,
  TrackItem,
} from "./types";

const COUNTRIES_GEOJSON = feature(
  worldAtlas as unknown as Topology<{ countries: GeometryCollection }>,
  (worldAtlas as unknown as Topology<{ countries: GeometryCollection }>).objects.countries
) as unknown as FeatureCollection;

const ENTITY_COLORS: Record<string, [number, number, number]> = {
  port: [56, 189, 248],
  chokepoint: [14, 165, 233],
  airport: [167, 139, 250],
  power_plant: [251, 191, 36],
  refinery: [249, 115, 22],
};

const DEFAULT_VIEW = {
  longitude: -5.45,
  latitude: 36.02,
  zoom: 6.8,
  minZoom: 0.5,
  maxZoom: 12,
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

function toIsoInput(iso: string): string {
  return iso.slice(0, 19) + "Z";
}

function stepIso(iso: string, deltaMinutes: number): string {
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return new Date(dt.getTime() + deltaMinutes * 60_000).toISOString().slice(0, 19) + "Z";
}

export function App() {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [aois, setAois] = useState<AoiInfo[]>([]);
  const [selectedAoi, setSelectedAoi] = useState<string>("gibraltar_wmed");
  const [tV, setTV] = useState<string>("2026-12-27T09:04:00Z");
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
    uncertaintyRings: true,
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
    }, 120);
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
    const out: LayersList = [
      new GeoJsonLayer({
        id: "ocean",
        data: OCEAN_SPHERE,
        filled: true,
        stroked: false,
        getFillColor: [7, 15, 26, 255],
        pickable: false,
      }),
      new GeoJsonLayer({
        id: "land-countries",
        data: COUNTRIES_GEOJSON,
        filled: true,
        stroked: true,
        getFillColor: [18, 28, 40, 255],
        getLineColor: [56, 86, 114, 180],
        lineWidthMinPixels: 1,
        pickable: false,
      }),
    ];

    if (layersEnabled.aoiBox && aoiBoxFeature) {
      out.push(
        new GeoJsonLayer({
          id: "aoi-box",
          data: aoiBoxFeature,
          filled: false,
          stroked: true,
          getLineColor: [56, 189, 248, 170],
          lineWidthMinPixels: 1.5,
          pickable: false,
        })
      );
    }

    if (layersEnabled.h3Hex && h3Counts.length > 0) {
      out.push(
        new H3HexagonLayer<{ hex: string; count: number }>({
          id: "h3-density",
          data: h3Counts,
          getHexagon: (d) => d.hex,
          getFillColor: (d) => [56, 189, 248, Math.min(180, 40 + d.count * 25)],
          getLineColor: [56, 189, 248, 140],
          lineWidthMinPixels: 1,
          extruded: false,
          pickable: true,
        }) as never
      );
    }

    if (layersEnabled.uncertaintyRings) {
      const coarse = visibleEvents.filter(
        (e) => e.geo_precision === "country" || e.geo_precision === "admin1"
      );
      if (coarse.length > 0) {
        out.push(
          new ScatterplotLayer<EventItem>({
            id: "event-uncertainty-rings",
            data: coarse,
            getPosition: (d) => [d.lon as number, d.lat as number],
            getRadius: (d) => Math.min(d.geo_radius_m ?? 75_000, 120_000),
            filled: true,
            stroked: true,
            getFillColor: [245, 158, 11, 20],
            getLineColor: [245, 158, 11, 140],
            lineWidthMinPixels: 1.2,
            pickable: false,
          }) as never
        );
      }
    }

    if (layersEnabled.infra && snapshot) {
      out.push(
        new ScatterplotLayer<EntityItem>({
          id: "osm-infra",
          data: snapshot.entities,
          getPosition: (d) => [d.lon, d.lat],
          getRadius: (d) => (d.entity_type === "chokepoint" ? 2800 : 1200),
          radiusMinPixels: 3,
          radiusMaxPixels: 9,
          getFillColor: (d) => [...(ENTITY_COLORS[d.entity_type] ?? [148, 163, 184]), 210],
          stroked: true,
          getLineColor: [5, 9, 15, 220],
          lineWidthMinPixels: 1,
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
                    text: `${info.object.name}\n[${info.object.entity_type}]`,
                  }
                : null
            );
          },
        }) as never
      );
    }

    if (layersEnabled.infraArcs && snapshot) {
      out.push(
        new ArcLayer<EventEntityLinkItem>({
          id: "infra-arcs",
          data: snapshot.event_entity_links,
          getSourcePosition: (d) => d.src_pos,
          getTargetPosition: (d) => d.dst_pos,
          getSourceColor: [244, 63, 94, 220],
          getTargetColor: [56, 189, 248, 220],
          getWidth: (d) => Math.max(1.5, d.score * 4),
          getHeight: 0.35,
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
              text: `${info.object.relation_type}\n-> ${info.object.entity_name}\nscore=${info.object.score.toFixed(2)} | dist=${distKm}`,
            });
          },
        }) as never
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
          getHeight: 0.45,
          pickable: true,
          onClick: (info: PickingInfo<EventLinkItem>) => {
            if (info.object) {
              setSelection({ kind: "event_link", data: info.object });
              setArtifact(null);
            }
          },
        }) as never
      );
    }

    if (visibleEvents.length > 0) {
      out.push(
        new ScatterplotLayer<EventItem>({
          id: "world-events",
          data: visibleEvents,
          getPosition: (d) => [d.lon as number, d.lat as number],
          getRadius: (d) => {
            if (d.source_id === "usgs_eq") return 3500 + (d.severity ?? 30) * 90;
            if (d.source_id === "nasa_firms") return 2200;
            return 2800;
          },
          radiusMinPixels: 5,
          radiusMaxPixels: 18,
          getFillColor: (d) => {
            if (d.source_id === "usgs_eq") return [244, 63, 94, 235];
            if (d.source_id === "nasa_firms") return [249, 115, 22, 235];
            return [245, 158, 11, 215];
          },
          stroked: true,
          getLineColor: [255, 255, 255, 200],
          lineWidthMinPixels: 1.5,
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
                    text: `${info.object.source_id} (${info.object.geo_precision})\n${info.object.summary ?? info.object.logical_key}`,
                  }
                : null
            );
          },
        }) as never
      );
    }

    if (visibleTracks.length > 0) {
      const trails = visibleTracks.filter((tr) => tr.trail.length >= 2);
      if (trails.length > 0) {
        out.push(
          new PathLayer<TrackItem>({
            id: "track-trails",
            data: trails,
            getPath: (d) => d.trail,
            getColor: (d) => (d.kind === "aircraft" ? [16, 185, 129, 180] : [56, 189, 248, 180]),
            widthMinPixels: 2,
            pickable: false,
          }) as never
        );
      }
      out.push(
        new ScatterplotLayer<TrackItem>({
          id: "live-tracks",
          data: visibleTracks,
          getPosition: (d) => [d.lon, d.lat],
          getRadius: 2600,
          radiusMinPixels: 5,
          radiusMaxPixels: 10,
          getFillColor: (d) =>
            d.kind === "aircraft" ? [16, 185, 129, 240] : [56, 189, 248, 240],
          stroked: true,
          getLineColor: [255, 255, 255, 230],
          lineWidthMinPixels: 1.5,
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
            const alt =
              info.object.altitude_m !== null ? `${Math.round(info.object.altitude_m)}m` : "sfc";
            setHoverInfo({
              x: info.x,
              y: info.y,
              text: `${info.object.label} (${info.object.track_id})\nalt=${alt} | spd=${Math.round(info.object.velocity)}`,
            });
          },
        }) as never
      );
    }

    return out;
  }, [
    layersEnabled,
    aoiBoxFeature,
    h3Counts,
    visibleEvents,
    visibleTracks,
    snapshot,
  ]);

  const counts = snapshot?.meta.counts ?? {};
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

  const usgsCount = snapshot?.events.filter((e) => e.source_id === "usgs_eq").length ?? 0;
  const gdeltCount = snapshot?.events.filter((e) => e.source_id === "gdelt_events").length ?? 0;
  const firmsCount = snapshot?.events.filter((e) => e.source_id === "nasa_firms").length ?? 0;
  const openskyCount = snapshot?.tracks.filter((t) => t.kind === "aircraft").length ?? 0;
  const aisCount = snapshot?.tracks.filter((t) => t.kind === "vessel").length ?? 0;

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

      <div className="top-badge">
        <strong>NETON // C2-ISR</strong>
        <span>schema={health?.schema_version ?? "..."}</span>
        <span>AOI={selectedAoi}</span>
        <span>{snapshot ? `${snapshot.meta.query_ms} ms` : "..."}</span>
        {apiError && <span className="error-banner">{apiError}</span>}
      </div>

      <aside className="left-rail">
        <div>
          <h3 className="section-title">Layers</h3>
          {(
            [
              ["infra", "OSM Infra", "#38bdf8", counts.entities ?? 0],
              ["usgs", "USGS Earthquakes", "#f43f5e", usgsCount],
              ["gdelt", "GDELT Events", "#f59e0b", gdeltCount],
              ["opensky", "OpenSky ADS-B", "#10b981", openskyCount],
              ["ais", "AIS Maritime", "#0ea5e9", aisCount],
              ["firms", "FIRMS Thermal", "#f97316", firmsCount],
              ["infraArcs", "Infra Exposure Arcs", "#f43f5e", counts.event_entity_links ?? 0],
              ["eventArcs", "Cluster/Cooc Arcs", "#f59e0b", counts.event_links ?? 0],
              ["uncertaintyRings", "Coarse Geo Rings", "#f59e0b", 0],
              ["h3Hex", "H3 r5 Density", "#38bdf8", h3Counts.length],
              ["aoiBox", "AOI Bounding Box", "#38bdf8", 1],
            ] as const
          ).map(([key, label, color, cnt]) => (
            <div key={key} className="layer-row" onClick={() => toggleLayer(key)}>
              <label onClick={(e) => e.stopPropagation()}>
                <input
                  type="checkbox"
                  checked={layersEnabled[key]}
                  onChange={() => toggleLayer(key)}
                />
                <span className="swatch" style={{ background: color }} />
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
              Center: Strait of Gibraltar
            </button>
            {(health?.timeline_bookmarks ?? []).map((bm) => (
              <button key={bm.id} className="btn" onClick={() => jumpToBookmark(bm)}>
                {bm.label}
              </button>
            ))}
          </div>
        </div>

        <div className="status-note">
          <div>
            AIS: {health?.silver_row_counts?.ais_positions ?? 0} rows
            {!(health?.silver_row_counts?.ais_positions) ? " — add AISSTREAM_API_KEY" : ""}
          </div>
          <div>
            FIRMS: {health?.source_counts?.nasa_firms ?? 0} rows
            {!(health?.source_counts?.nasa_firms) ? " — add FIRMS_MAP_KEY" : ""}
          </div>
          <div>Mode: {snapshot?.meta.event_window_mode ?? "..."}</div>
        </div>
      </aside>

      {selection && (
        <aside className="right-drawer">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <h3 className="section-title" style={{ margin: 0 }}>
              Inspector // {selection.kind}
            </h3>
            <button className="btn" onClick={() => setSelection(null)}>
              Close
            </button>
          </div>

          {selection.kind === "event" && (
            <>
              <table className="kv-table">
                <tbody>
                  <tr><td>key</td><td>{selection.data.logical_key}</td></tr>
                  <tr><td>source</td><td>{selection.data.source_id}</td></tr>
                  <tr><td>type</td><td>{selection.data.event_type}</td></tr>
                  <tr><td>summary</td><td>{selection.data.summary ?? "—"}</td></tr>
                  <tr><td>event_time</td><td>{selection.data.event_time} ({selection.data.time_precision})</td></tr>
                  <tr><td>src_time</td><td>{selection.data.source_event_time ?? "—"}</td></tr>
                  <tr><td>ingested_at</td><td>{selection.data.ingested_at}</td></tr>
                  <tr><td>geo</td><td>{selection.data.geo_precision} ({selection.data.lat?.toFixed(4)}, {selection.data.lon?.toFixed(4)})</td></tr>
                  <tr><td>h3_r5</td><td>{selection.data.h3_r5 ?? "—"}</td></tr>
                  <tr><td>revision</td><td>v{selection.data.revision_no}</td></tr>
                  <tr><td>artifact</td><td>{selection.data.artifact_id.slice(0, 16)}…</td></tr>
                </tbody>
              </table>

              {activeCluster && (
                <div>
                  <h4 className="section-title">Anti-Echo Cluster</h4>
                  <table className="kv-table">
                    <tbody>
                      <tr><td>members</td><td>{activeCluster.member_count}</td></tr>
                      <tr><td>domains</td><td>{activeCluster.unique_source_count} ({activeCluster.domains.join(", ")})</td></tr>
                      <tr><td>method</td><td>{activeCluster.method_version}</td></tr>
                    </tbody>
                  </table>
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
              <table className="kv-table">
                <tbody>
                  <tr><td>name</td><td>{selection.data.name}</td></tr>
                  <tr><td>type</td><td>{selection.data.entity_type}</td></tr>
                  <tr><td>coords</td><td>{selection.data.lat.toFixed(4)}, {selection.data.lon.toFixed(4)}</td></tr>
                  <tr><td>h3_r5</td><td>{selection.data.h3_r5 ?? "—"}</td></tr>
                  <tr>
                    <td>ids</td>
                    <td>{selection.data.identifiers.map((i) => `${i.scheme}:${i.value}`).join(", ")}</td>
                  </tr>
                </tbody>
              </table>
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
              <table className="kv-table">
                <tbody>
                  <tr><td>id</td><td>{selection.data.track_id}</td></tr>
                  <tr><td>label</td><td>{selection.data.label}</td></tr>
                  <tr><td>kind</td><td>{selection.data.kind}</td></tr>
                  <tr><td>coords</td><td>{selection.data.lat.toFixed(4)}, {selection.data.lon.toFixed(4)}</td></tr>
                  <tr><td>alt_m</td><td>{selection.data.altitude_m ?? "—"}</td></tr>
                  <tr><td>speed</td><td>{selection.data.velocity}</td></tr>
                  <tr><td>heading</td><td>{selection.data.heading_deg}°</td></tr>
                  <tr><td>squawk</td><td>{selection.data.squawk ?? "—"}</td></tr>
                  <tr><td>event_time</td><td>{selection.data.event_time}</td></tr>
                  <tr><td>ingested_at</td><td>{selection.data.ingested_at}</td></tr>
                  <tr><td>h3_r5</td><td>{selection.data.h3_r5 ?? "—"}</td></tr>
                </tbody>
              </table>
              <button
                className="btn btn-active"
                onClick={() => void inspectArtifact(selection.data.artifact_id)}
              >
                Load Raw Bronze Provenance
              </button>
            </>
          )}

          {selection.kind === "entity_link" && (
            <table className="kv-table">
              <tbody>
                <tr><td>relation</td><td>{selection.data.relation_type}</td></tr>
                <tr><td>entity</td><td>{selection.data.entity_name} ({selection.data.entity_type})</td></tr>
                <tr><td>score</td><td>{selection.data.score.toFixed(3)}</td></tr>
                <tr><td>ring_k</td><td>{String(selection.data.evidence.ring_k ?? "—")}</td></tr>
                <tr><td>haversine_m</td><td>{String(selection.data.evidence.haversine_m ?? "—")}</td></tr>
                <tr><td>method</td><td>{selection.data.method_version}</td></tr>
              </tbody>
            </table>
          )}

          {selection.kind === "event_link" && (
            <table className="kv-table">
              <tbody>
                <tr><td>relation</td><td>{selection.data.relation_type}</td></tr>
                <tr><td>score</td><td>{selection.data.score.toFixed(3)}</td></tr>
                <tr><td>method</td><td>{selection.data.method_version}</td></tr>
                <tr><td>evidence</td><td>{JSON.stringify(selection.data.evidence)}</td></tr>
              </tbody>
            </table>
          )}

          {artifactError && <div className="error-banner">{artifactError}</div>}
          {artifact && (
            <div>
              <h4 className="section-title">
                Bronze {artifact.artifact_id.slice(0, 12)} ({artifact.raw_size_bytes} B)
              </h4>
              <pre className="raw-pre">{artifact.snippet}</pre>
            </div>
          )}
        </aside>
      )}

      <footer className="bottom-bar">
        <div className="time-row">
          <div className="time-group">
            <span>T_v (UTC):</span>
            <input
              className="time-input"
              value={tV}
              onChange={(e) => {
                setTV(e.target.value);
                if (lockTk) setTK(e.target.value);
              }}
              size={22}
            />
            <button className="btn" onClick={() => setTV((p) => stepIso(p, -15))}>
              -15m
            </button>
            <button className="btn" onClick={() => setTV((p) => stepIso(p, 15))}>
              +15m
            </button>
          </div>

          <div className="time-group">
            <span>T_k (UTC):</span>
            <input
              className="time-input"
              value={lockTk ? tV : tK}
              disabled={lockTk}
              onChange={(e) => setTK(e.target.value)}
              size={22}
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

          <button className="btn btn-active" onClick={() => setPlaying((p) => !p)}>
            {playing ? "Pause" : "Play"}
          </button>

          <button
            className="btn"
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
            <span>Track window:</span>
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
            <span>Event window:</span>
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
            <span>events={counts.events ?? 0}</span>
            <span>tracks={counts.tracks ?? 0}</span>
            <span>arcs={(counts.event_links ?? 0) + (counts.event_entity_links ?? 0)}</span>
          </div>
        </div>
      </footer>

      {hoverInfo && (
        <div className="tooltip-box" style={{ left: hoverInfo.x + 12, top: hoverInfo.y + 12 }}>
          {hoverInfo.text}
        </div>
      )}
    </div>
  );
}
