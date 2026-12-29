import { MapView, type MapViewState } from "@deck.gl/core";
import { ScatterplotLayer, TextLayer } from "@deck.gl/layers";
import { DeckGL } from "@deck.gl/react";
import { useMemo, useState } from "react";
import type { V4Entity, V4LayerPoint, V4WorldStateResponse } from "../../api/v4";

interface TacticalMapDeckProps {
  worldState: V4WorldStateResponse | null;
  deltaX?: Record<string, number>;
  selectedEntityId?: string | null;
  onSelectEntity?: (entityId: string) => void;
}

type LayerKey = "entities" | "sar" | "thermal" | "kinematic" | "orbital" | "events";

const INITIAL_VIEW: MapViewState = {
  longitude: 38,
  latitude: 24,
  zoom: 1.55,
  pitch: 0,
  bearing: 0,
  minZoom: 0.8,
  maxZoom: 12,
};

function entityColor(type: string, shockVal: number): [number, number, number, number] {
  if (Math.abs(shockVal) > 0.15) {
    return shockVal > 0 ? [227, 111, 117, 235] : [130, 180, 230, 220];
  }
  switch (type) {
    case "Chokepoint":
      return [224, 178, 98, 230];
    case "Facility":
      return [230, 234, 240, 220];
    case "Organization":
      return [170, 190, 215, 210];
    default:
      return [150, 162, 178, 200];
  }
}

export function TacticalMapDeck({
  worldState,
  deltaX = {},
  selectedEntityId,
  onSelectEntity,
}: TacticalMapDeckProps) {
  const [viewState, setViewState] = useState<MapViewState>(INITIAL_VIEW);
  const [activeLayers, setActiveLayers] = useState<Record<LayerKey, boolean>>({
    entities: true,
    sar: true,
    thermal: true,
    kinematic: true,
    orbital: true,
    events: false,
  });
  const [hoverText, setHoverText] = useState<string | null>(null);

  const geoEntities = useMemo<V4Entity[]>(
    () =>
      (worldState?.entities ?? []).filter(
        (e) => e.lat !== null && e.lon !== null && Number.isFinite(e.lat) && Number.isFinite(e.lon)
      ),
    [worldState]
  );

  const layers = useMemo(() => {
    const out = [];
    if (activeLayers.events && worldState?.layers.recent_events.length) {
      out.push(
        new ScatterplotLayer<V4LayerPoint>({
          id: "v4-events",
          data: worldState.layers.recent_events,
          getPosition: (d) => [d.lon, d.lat],
          getFillColor: [122, 132, 148, 90],
          getRadius: 85_000,
          radiusMinPixels: 2.5,
          radiusMaxPixels: 9,
          pickable: true,
          onHover: (info) =>
            setHoverText(
              info.object
                ? `[EVT] ${info.object.event_type ?? "event"} · ${info.object.source_id ?? ""}`
                : null
            ),
        })
      );
    }

    if (activeLayers.thermal && worldState?.layers.thermal_hotspots.length) {
      out.push(
        new ScatterplotLayer<V4LayerPoint>({
          id: "v4-thermal",
          data: worldState.layers.thermal_hotspots,
          getPosition: (d) => [d.lon, d.lat],
          getFillColor: [209, 61, 69, 175],
          getRadius: 120_000,
          radiusMinPixels: 3.5,
          radiusMaxPixels: 11,
          pickable: true,
          onHover: (info) =>
            setHoverText(
              info.object ? `[THERMAL] ${info.object.summary || info.object.source_id}` : null
            ),
        })
      );
    }

    if (activeLayers.sar && worldState?.layers.sar_dark_vessels.length) {
      out.push(
        new ScatterplotLayer<V4LayerPoint>({
          id: "v4-sar-dark",
          data: worldState.layers.sar_dark_vessels,
          getPosition: (d) => [d.lon, d.lat],
          getFillColor: [224, 178, 98, 215],
          getLineColor: [255, 232, 175, 255],
          stroked: true,
          lineWidthMinPixels: 1,
          getRadius: 160_000,
          radiusMinPixels: 4.5,
          radiusMaxPixels: 13,
          pickable: true,
          onHover: (info) =>
            setHoverText(
              info.object
                ? `[SAR] ${info.object.kind ?? "detection"} · ${info.object.scene_id?.slice(0, 24) ?? ""}`
                : null
            ),
        })
      );
    }

    if (activeLayers.kinematic && worldState?.layers.kinematic_alerts.length) {
      out.push(
        new ScatterplotLayer<V4LayerPoint>({
          id: "v4-kinematic-alerts",
          data: worldState.layers.kinematic_alerts,
          getPosition: (d) => [d.lon, d.lat],
          getFillColor: [209, 61, 69, 120],
          getLineColor: [227, 111, 117, 255],
          stroked: true,
          lineWidthMinPixels: 1.5,
          getRadius: 210_000,
          radiusMinPixels: 5,
          radiusMaxPixels: 16,
          pickable: true,
          onHover: (info) =>
            setHoverText(
              info.object
                ? `[ALERT] ${info.object.alert_type ?? "kinematic"} · ${info.object.title ?? ""}`
                : null
            ),
        })
      );
    }

    if (activeLayers.orbital && worldState?.layers.orbital_overpasses.length) {
      out.push(
        new ScatterplotLayer<V4LayerPoint>({
          id: "v4-orbital",
          data: worldState.layers.orbital_overpasses,
          getPosition: (d) => [d.lon, d.lat],
          getFillColor: [180, 210, 240, 170],
          getRadius: 180_000,
          radiusMinPixels: 4,
          radiusMaxPixels: 12,
          pickable: true,
          onHover: (info) =>
            setHoverText(info.object ? `[ORBIT] ${info.object.title ?? info.object.id}` : null),
        })
      );
    }

    if (activeLayers.entities && geoEntities.length) {
      out.push(
        new ScatterplotLayer<V4Entity>({
          id: "v4-entities",
          data: geoEntities,
          getPosition: (d) => [d.lon ?? 0, d.lat ?? 0],
          getFillColor: (d) => entityColor(d.object_type, deltaX[d.entity_id] ?? 0),
          getLineColor: (d) =>
            d.entity_id === selectedEntityId ? [255, 255, 255, 255] : [25, 30, 40, 220],
          stroked: true,
          lineWidthMinPixels: 1.5,
          getRadius: (d) => {
            const shock = Math.abs(deltaX[d.entity_id] ?? 0);
            const base = d.object_type === "Chokepoint" ? 240_000 : 170_000;
            return base + shock * 280_000;
          },
          radiusMinPixels: 5,
          radiusMaxPixels: 20,
          pickable: true,
          updateTriggers: {
            getFillColor: [deltaX],
            getRadius: [deltaX],
            getLineColor: [selectedEntityId],
          },
          onHover: (info) => {
            if (!info.object) {
              setHoverText(null);
              return;
            }
            const dx = deltaX[info.object.entity_id] ?? 0;
            setHoverText(
              `${info.object.canonical_name} (${info.object.object_type})${
                Math.abs(dx) > 1e-6 ? ` · Δx=${dx.toFixed(3)}` : ""
              }`
            );
          },
          onClick: (info) => {
            if (info.object && onSelectEntity) {
              onSelectEntity(info.object.entity_id);
            }
          },
        }),
        new TextLayer<V4Entity>({
          id: "v4-entity-labels",
          data: geoEntities.filter((e) => e.object_type === "Chokepoint" || Math.abs(deltaX[e.entity_id] ?? 0) > 0.1),
          getPosition: (d) => [d.lon ?? 0, d.lat ?? 0],
          getText: (d) => d.entity_id.replace("CHOKEPOINT_", ""),
          getSize: 10,
          getColor: [230, 234, 240, 210],
          getPixelOffset: [0, -12],
          fontFamily: "JetBrains Mono, monospace",
          pickable: false,
          updateTriggers: { data: [deltaX] },
        })
      );
    }
    return out;
  }, [activeLayers, worldState, geoEntities, deltaX, selectedEntityId, onSelectEntity]);

  const counts = worldState?.counts;
  const toggles: { key: LayerKey; label: string; count: number; color: string }[] = [
    { key: "entities", label: "ONTOLOGY", count: geoEntities.length, color: "#e6eaf0" },
    { key: "sar", label: "SAR DARK", count: counts?.sar_dark_vessels ?? 0, color: "#e0b262" },
    { key: "thermal", label: "THERMAL", count: counts?.thermal_hotspots ?? 0, color: "#e36f75" },
    { key: "kinematic", label: "ALERTS", count: counts?.kinematic_alerts ?? 0, color: "#d13d45" },
    { key: "orbital", label: "ORBIT", count: counts?.orbital_overpasses ?? 0, color: "#b4d2f0" },
    { key: "events", label: "EVENTS", count: counts?.recent_events ?? 0, color: "#7a8494" },
  ];

  return (
    <div
      style={{
        position: "relative",
        height: "100%",
        width: "100%",
        background: "radial-gradient(circle at 50% 45%, #111822 0%, #07090c 75%)",
        border: "1px solid var(--border-default)",
        borderRadius: 6,
        overflow: "hidden",
      }}
    >
      {/* Subtle equirectangular graticule SVG backdrop */}
      <svg
        viewBox="-180 -90 360 180"
        preserveAspectRatio="none"
        style={{
          position: "absolute",
          inset: 0,
          width: "100%",
          height: "100%",
          opacity: 0.16,
          pointerEvents: "none",
        }}
      >
        {[-120, -60, 0, 60, 120].map((lon) => (
          <line key={`lon-${lon}`} x1={lon} y1={-90} x2={lon} y2={90} stroke="#6b7a90" strokeWidth="0.35" />
        ))}
        {[-60, -30, 0, 30, 60].map((lat) => (
          <line key={`lat-${lat}`} x1={-180} y1={lat} x2={180} y2={lat} stroke="#6b7a90" strokeWidth="0.35" />
        ))}
      </svg>

      <DeckGL
        views={new MapView({ repeat: true })}
        viewState={viewState}
        onViewStateChange={(e) => setViewState(e.viewState as MapViewState)}
        controller={true}
        layers={layers}
        style={{ position: "absolute", inset: "0" }}
      />

      {/* Top-left layer header & toggles */}
      <div
        style={{
          position: "absolute",
          top: 8,
          left: 8,
          right: 8,
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 6,
          pointerEvents: "none",
        }}
      >
        <div
          className="mono"
          style={{
            pointerEvents: "auto",
            fontSize: 10,
            letterSpacing: "0.06em",
            color: "var(--text-primary)",
            background: "rgba(10, 13, 18, 0.85)",
            border: "1px solid var(--border-default)",
            borderRadius: 4,
            padding: "3px 7px",
          }}
        >
          TACTICAL MAP · H3 / SPATIAL
        </div>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 4, pointerEvents: "auto" }}>
          {toggles.map((t) => (
            <button
              key={t.key}
              type="button"
              onClick={() => setActiveLayers((prev) => ({ ...prev, [t.key]: !prev[t.key] }))}
              className="mono"
              style={{
                fontSize: 9.5,
                padding: "2px 6px",
                borderRadius: 4,
                border: `1px solid ${activeLayers[t.key] ? "rgba(255,255,255,0.22)" : "var(--border-subtle)"}`,
                background: activeLayers[t.key] ? "rgba(18,22,30,0.9)" : "rgba(10,13,18,0.55)",
                color: activeLayers[t.key] ? "var(--text-primary)" : "var(--text-muted)",
                display: "inline-flex",
                alignItems: "center",
                gap: 4,
              }}
            >
              <span
                style={{
                  width: 5,
                  height: 5,
                  borderRadius: "50%",
                  background: activeLayers[t.key] ? t.color : "#4b5463",
                }}
              />
              {t.label} {t.count}
            </button>
          ))}
        </div>
      </div>

      {/* Empty-state live telemetry notice when optional streams are absent */}
      {(counts?.thermal_hotspots ?? 0) === 0 && (counts?.orbital_overpasses ?? 0) === 0 && (
        <div
          className="mono"
          style={{
            position: "absolute",
            bottom: 8,
            left: 8,
            fontSize: 9.5,
            color: "var(--text-muted)",
            background: "rgba(10,13,18,0.82)",
            border: "1px solid var(--border-subtle)",
            borderRadius: 4,
            padding: "2px 7px",
          }}
        >
          THERMAL / ORBITAL LIVE FEEDS IDLE — SHOWING ONTOLOGY &amp; SAR / EVENT LAYERS
        </div>
      )}

      {hoverText && (
        <div
          className="mono"
          style={{
            position: "absolute",
            bottom: 8,
            right: 8,
            maxWidth: 320,
            fontSize: 10,
            color: "var(--text-primary)",
            background: "rgba(10,13,18,0.94)",
            border: "1px solid var(--border-strong)",
            borderRadius: 4,
            padding: "3px 8px",
            pointerEvents: "none",
          }}
        >
          {hoverText}
        </div>
      )}
    </div>
  );
}
