import { useState } from "react";
import { ChevronDown, ChevronRight, FileCode2, Layers, PanelLeftClose } from "lucide-react";
import { ICONS } from "../../lib/icons";
import { toIsoInput } from "../../lib/presets";
import { useTerminalStore, type LayerToggles } from "../../store/useTerminalStore";
import type { BasemapMode } from "../../types/api";

interface LayerDockProps {
  onInspectArtifact: (sha256: string) => void;
}

interface RowSpec {
  key: keyof LayerToggles;
  label: string;
  color: string;
  count: number;
  icon?: string;
  lastDataKey?: string;
}

export function LayerDock({ onInspectArtifact }: LayerDockProps) {
  const open = useTerminalStore((s) => s.layerDockOpen);
  const setOpen = useTerminalStore((s) => s.setLayerDockOpen);
  const basemap = useTerminalStore((s) => s.basemap);
  const setBasemap = useTerminalStore((s) => s.setBasemap);
  const showLabelsOverlay = useTerminalStore((s) => s.showLabelsOverlay);
  const setShowLabelsOverlay = useTerminalStore((s) => s.setShowLabelsOverlay);
  const s2Scene = useTerminalStore((s) => s.s2Scene);
  const s2Enabled = useTerminalStore((s) => s.s2Enabled);
  const setS2Enabled = useTerminalStore((s) => s.setS2Enabled);
  const s2Opacity = useTerminalStore((s) => s.s2Opacity);
  const setS2Opacity = useTerminalStore((s) => s.setS2Opacity);
  const layers = useTerminalStore((s) => s.layers);
  const toggleLayer = useTerminalStore((s) => s.toggleLayer);

  const health = useTerminalStore((s) => s.health);
  const snapshot = useTerminalStore((s) => s.snapshot);
  const vectorCounts = useTerminalStore((s) => s.vectorCounts);
  const orbits = useTerminalStore((s) => s.orbits);
  const weather = useTerminalStore((s) => s.weather);
  const sarDetections = useTerminalStore((s) => s.sarDetections);
  const extraLayers = useTerminalStore((s) => s.extraLayers);
  const alerts = useTerminalStore((s) => s.alerts);
  const intelFeed = useTerminalStore((s) => s.intelFeed);
  const setInspectorOpen = useTerminalStore((s) => s.setInspectorOpen);
  const setInspectorTab = useTerminalStore((s) => s.setInspectorTab);
  const setSelection = useTerminalStore((s) => s.setSelection);
  const setTV = useTerminalStore((s) => s.setTV);
  const setTrackWindowMin = useTerminalStore((s) => s.setTrackWindowMin);

  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const toggleSection = (id: string) =>
    setCollapsed((p) => ({ ...p, [id]: !p[id] }));

  if (!open) return null;

  const tracks = snapshot?.tracks ?? [];
  const events = snapshot?.events ?? [];
  const entities = snapshot?.entities ?? [];
  const counts = snapshot?.meta.counts ?? {};
  const latestMap = health?.latest_by_source ?? {};

  const openskyCnt = tracks.filter((t) => t.kind === "aircraft").length;
  const aisCnt = tracks.filter((t) => t.kind === "vessel").length;
  const milCnt = extraLayers?.adsb_aircraft.filter((a) => a.is_military).length ?? 0;
  const quakeCnt = events.filter((e) => e.source_id === "usgs_eq" || e.source_id === "ign_eq").length;
  const gdeltCnt = events.filter((e) => e.source_id === "gdelt_events").length;
  const hazardsCnt = events.filter(
    (e) => e.source_id === "gdacs" || e.source_id === "nasa_eonet" || e.source_id === "safecast"
  ).length;
  const firmsCnt = events.filter((e) => e.source_id === "nasa_firms").length;
  const coarseCnt = events.filter(
    (e) => e.geo_precision === "country" || e.geo_precision === "admin1"
  ).length;
  const powerCnt = entities.filter(
    (e) => e.entity_type === "power_plant" || e.entity_type === "substation"
  ).length;
  const globalInfraCnt = entities.filter(
    (e) =>
      e.entity_type === "landing_point" ||
      e.entity_type === "sdr_receiver" ||
      e.entity_type === "camera"
  ).length;
  const coreInfraCnt = entities.length - powerCnt - globalInfraCnt;
  const alertGeoCnt = alerts.filter((a) => a.lat !== null && a.lon !== null).length;

  const jumpToLastData = (srcKey: string) => {
    const raw = latestMap[srcKey];
    if (!raw) return;
    setTV(toIsoInput(raw));
    if (srcKey === "opensky_states" || srcKey === "digitraffic_ais") {
      setTrackWindowMin(120);
    }
  };

  const sections: { id: string; title: string; rows: RowSpec[] }[] = [
    {
      id: "moving",
      title: "Live Moving & EW",
      rows: [
        { key: "alertBeacons", label: "Alert Reticles", color: "#C93B43", count: alertGeoCnt },
        { key: "ais", label: "Routine AIS (Opt-in)", color: "#7C8798", count: aisCnt, icon: ICONS.vessel.url, lastDataKey: "digitraffic_ais" },
        { key: "opensky", label: "Routine Civil Air (Opt-in)", color: "#C8D0DC", count: openskyCnt, icon: ICONS.aircraftCivil.url, lastDataKey: "opensky_states" },
        { key: "adsbMil", label: "MIL / Tanker-ISR", color: "#C9B38C", count: milCnt, icon: ICONS.aircraftMil.url, lastDataKey: "adsb_states" },
        { key: "gpsjam", label: "GPSJam (H3 r4)", color: "#C9B38C", count: extraLayers?.gpsjam_cells.length ?? 0, lastDataKey: "gpsjam_h3" },
        { key: "orbits", label: "Orbits (SGP4 live)", color: "#E6EAF0", count: orbits.length, icon: ICONS.satellite.url },
        { key: "trails", label: "Track Trails (Opt-in)", color: "#7C8798", count: tracks.filter((t) => t.trail.length >= 2).length },
      ],
    },
    {
      id: "events",
      title: "Events, SAR & Env",
      rows: [
        { key: "quakes", label: "USGS + IGN Quakes", color: "#C78A2E", count: quakeCnt, icon: ICONS.earthquake.url, lastDataKey: "ign_eq" },
        { key: "gdelt", label: "GDELT Incidents", color: "#C78A2E", count: gdeltCnt, icon: ICONS.news.url, lastDataKey: "gdelt_events" },
        { key: "globalHazards", label: "GDACS / EONET / Rad", color: "#7C8798", count: hazardsCnt, icon: ICONS.disaster.url, lastDataKey: "gdacs" },
        { key: "sar", label: "S-1 CFAR (Preview)", color: "#E6EAF0", count: sarDetections.length, icon: ICONS.sarTarget.url },
        { key: "cyber", label: "Cyber / IODA", color: "#C78A2E", count: intelFeed?.advisories.length ?? 0, icon: ICONS.cyberAlert.url },
        { key: "firms", label: "FIRMS Thermal", color: "#C78A2E", count: firmsCnt, icon: ICONS.thermal.url },
        { key: "weather", label: "Open-Meteo Wind", color: "#7C8798", count: weather.length, icon: ICONS.windArrow.url, lastDataKey: "weather_grid" },
        { key: "uncertaintyRings", label: "Coarse Geo Rings", color: "#C78A2E", count: coarseCnt },
      ],
    },
    {
      id: "infra",
      title: "Networks & Infra",
      rows: [
        { key: "infraArcs", label: "Relationship Arcs", color: "#E6EAF0", count: counts.event_entity_links ?? 0 },
        { key: "eventArcs", label: "Cluster Cooc Lines (Opt-in)", color: "#7C8798", count: counts.event_links ?? 0 },
        { key: "infraCore", label: "Idle Sites (Opt-in)", color: "#7C8798", count: coreInfraCnt, icon: ICONS.port.url },
        { key: "globalInfra", label: "Landings / SDR / Cam", color: "#7C8798", count: globalInfraCnt, icon: ICONS.landing_point.url },
        { key: "powerPoints", label: "Power Plants", color: "#7C8798", count: powerCnt, icon: ICONS.power_plant.url },
        { key: "cables", label: "Submarine Cables", color: "#7C8798", count: vectorCounts.submarine_cable ?? 0 },
        { key: "pipelines", label: "Pipelines", color: "#7C8798", count: vectorCounts.pipeline ?? 0 },
        { key: "zones", label: "Military Zones", color: "#C93B43", count: vectorCounts.military_zone ?? 0 },
        { key: "airspace", label: "Closed Airspace / NOTAMs", color: "#C93B43", count: 5 },
        { key: "powerLines", label: "Power Lines", color: "#7C8798", count: vectorCounts.power_line ?? 0 },
        { key: "transport", label: "Rail & Highways", color: "#7C8798", count: (vectorCounts.rail ?? 0) + (vectorCounts.highway ?? 0) },
        { key: "h3Hex", label: "H3 r5 Density", color: "#7C8798", count: events.length + tracks.length },
        { key: "aoiBox", label: "AOI Boundary", color: "#C8D0DC", count: 1 },
      ],
    },
  ];

  return (
    <aside className="layer-dock" aria-label="Spatial layer controls">
      <div className="layer-dock-header">
        <span className="eyebrow" style={{ display: "flex", alignItems: "center", gap: 6, color: "var(--text-secondary)" }}>
          <Layers size={12} color="#9aa3ae" />
          Layers &amp; Basemap
        </span>
        <button
          type="button"
          className="btn btn-xs btn-icon"
          onClick={() => setOpen(false)}
          title="Collapse layer dock"
        >
          <PanelLeftClose size={12} />
        </button>
      </div>

      <div className="layer-dock-body">
        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          <div className="segmented">
            {([
              ["dark", "Slate"],
              ["satellite", "Sat"],
              ["offline", "Vector"],
            ] as [BasemapMode, string][]).map(([m, lbl]) => (
              <button
                key={m}
                type="button"
                className={`seg-btn ${basemap === m ? "active" : ""}`}
                onClick={() => setBasemap(m)}
              >
                {lbl}
              </button>
            ))}
          </div>
          {basemap !== "offline" && (
            <button
              type="button"
              className={`layer-row ${showLabelsOverlay ? "on" : ""}`}
              style={{ border: "none", background: "transparent", width: "100%" }}
              onClick={() => setShowLabelsOverlay(!showLabelsOverlay)}
            >
              <span className="layer-row-left">
                <span
                  className="layer-toggle-dot"
                  style={{ background: showLabelsOverlay ? "#e4e7eb" : "transparent" }}
                />
                <span>Boundaries &amp; Labels</span>
              </span>
            </button>
          )}
        </div>

        {/* Sentinel-2 L2A */}
        <div className="s2-card">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <span className="eyebrow" style={{ color: "var(--text-secondary)" }}>
              Sentinel-2 L2A
            </span>
            {s2Scene && (
              <button
                type="button"
                className={`btn btn-xs ${s2Enabled ? "btn-active" : ""}`}
                style={{ height: 18, padding: "0 5px", fontSize: 9 }}
                onClick={() => setS2Enabled(!s2Enabled)}
              >
                {s2Enabled ? "ON" : "OFF"}
              </button>
            )}
          </div>
          {s2Scene ? (
            <>
              <div className="mono" style={{ fontSize: 9.5, color: "var(--text-secondary)" }}>
                {s2Scene.platform.toUpperCase()} · {s2Scene.acquisition_time.slice(0, 10)} ·{" "}
                {s2Scene.cloud_cover_pct?.toFixed(1) ?? "?"}% cloud
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <input
                  type="range"
                  className="range-slider"
                  min={0}
                  max={100}
                  value={Math.round(s2Opacity * 100)}
                  aria-label="Sentinel-2 overlay opacity"
                  onChange={(e) => setS2Opacity(Number(e.target.value) / 100)}
                />
                <span className="mono" style={{ fontSize: 9, color: "var(--text-muted)", width: 26, textAlign: "right" }}>
                  {Math.round(s2Opacity * 100)}%
                </span>
              </div>
              <button
                type="button"
                className="btn btn-xs"
                onClick={() => {
                  setSelection(null, false);
                  setInspectorTab("detail");
                  setInspectorOpen(true);
                  onInspectArtifact(s2Scene.artifact_id);
                }}
              >
                <FileCode2 size={10} />
                Scene SHA-256
              </button>
            </>
          ) : (
            <div style={{ fontSize: 10, color: "var(--text-muted)" }}>
              No AOI scene ingested at T_k.
            </div>
          )}
        </div>

        {/* Grouped Layer Toggles */}
        {sections.map((sec) => {
          const isCol = !!collapsed[sec.id];
          return (
            <div key={sec.id} className="dock-section">
              <button
                type="button"
                className="dock-section-btn"
                onClick={() => toggleSection(sec.id)}
              >
                <span>{sec.title}</span>
                {isCol ? <ChevronRight size={11} /> : <ChevronDown size={11} />}
              </button>
              {!isCol &&
                sec.rows.map((r) => {
                  const on = layers[r.key];
                  const lastIso = r.lastDataKey ? latestMap[r.lastDataKey] : null;
                  const showJump = r.count === 0 && lastIso;
                  return (
                    <div
                      key={r.key}
                      role="checkbox"
                      aria-checked={on}
                      tabIndex={0}
                      className={`layer-row ${on ? "on" : ""}`}
                      onClick={() => toggleLayer(r.key)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          toggleLayer(r.key);
                        }
                      }}
                    >
                      <span className="layer-row-left">
                        <span
                          className="layer-toggle-dot"
                          style={{
                            background: on ? r.color : "transparent",
                            borderColor: on ? r.color : "var(--border-strong)",
                          }}
                        />
                        {r.icon && <img src={r.icon} alt="" className="layer-icon-img" />}
                        <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {r.label}
                        </span>
                      </span>
                      <span className="layer-count">
                        {showJump && (
                          <button
                            type="button"
                            className="last-data-btn"
                            title={`Jump T_v to last data (${lastIso.slice(0, 16).replace("T", " ")}Z)`}
                            onClick={(e) => {
                              e.stopPropagation();
                              jumpToLastData(r.lastDataKey!);
                            }}
                          >
                            Last data
                          </button>
                        )}
                        {r.count}
                      </span>
                    </div>
                  );
                })}
            </div>
          );
        })}
      </div>
    </aside>
  );
}
