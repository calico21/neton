import { useState } from "react";
import { ChevronDown, ChevronRight, FileCode2, Layers, PanelLeftClose } from "lucide-react";
import { ICONS } from "../../lib/icons";
import { useTerminalStore, type LayerToggles } from "../../store/useTerminalStore";
import type { BasemapMode } from "../../types/api";

interface LayerDockProps {
  onInspectArtifact: (sha256: string) => void;
}

interface RowSpec {
  key: keyof LayerToggles;
  label: string;
  color: string;
  count: number | string;
  icon?: string;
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

  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const toggleSection = (id: string) =>
    setCollapsed((p) => ({ ...p, [id]: !p[id] }));

  if (!open) return null;

  const tracks = snapshot?.tracks ?? [];
  const events = snapshot?.events ?? [];
  const entities = snapshot?.entities ?? [];
  const counts = snapshot?.meta.counts ?? {};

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

  const sections: { id: string; title: string; rows: RowSpec[] }[] = [
    {
      id: "moving",
      title: "Live Moving & EW",
      rows: [
        { key: "alertBeacons", label: "Fusion Alert Beacons", color: "#f43f5e", count: alertGeoCnt },
        { key: "ais", label: "Digitraffic Live AIS", color: "#38bdf8", count: aisCnt, icon: ICONS.vessel.url },
        { key: "opensky", label: "OpenSky ADS-B", color: "#10b981", count: openskyCnt, icon: ICONS.aircraftCivil.url },
        { key: "adsbMil", label: "adsb.lol Military", color: "#fb923c", count: milCnt, icon: ICONS.aircraftMil.url },
        { key: "gpsjam", label: "GPSJam (H3 r4)", color: "#ef4444", count: extraLayers?.gpsjam_cells.length ?? 0 },
        { key: "orbits", label: "Orbits (sgp4)", color: "#c084fc", count: orbits.length, icon: ICONS.satellite.url },
        { key: "trails", label: "Track Trails", color: "#10b981", count: tracks.filter((t) => t.trail.length >= 2).length },
      ],
    },
    {
      id: "events",
      title: "Events, SAR & Env",
      rows: [
        { key: "quakes", label: "USGS + IGN Quakes", color: "#fb7185", count: quakeCnt, icon: ICONS.earthquake.url },
        { key: "gdelt", label: "GDELT Incidents", color: "#fbbf24", count: gdeltCnt, icon: ICONS.news.url },
        { key: "globalHazards", label: "GDACS / EONET / Rad", color: "#fb923c", count: hazardsCnt, icon: ICONS.disaster.url },
        { key: "sar", label: "S-1 CFAR (Preview)", color: "#f472b6", count: sarDetections.length, icon: ICONS.sarTarget.url },
        { key: "cyber", label: "Cyber / IODA", color: "#a78bfa", count: intelFeed?.advisories.length ?? 0, icon: ICONS.cyberAlert.url },
        { key: "firms", label: "FIRMS Thermal", color: "#f97316", count: firmsCnt, icon: ICONS.thermal.url },
        { key: "weather", label: "Open-Meteo Wind", color: "#67e8f9", count: weather.length, icon: ICONS.windArrow.url },
        { key: "uncertaintyRings", label: "Coarse Geo Rings", color: "#f59e0b", count: coarseCnt },
      ],
    },
    {
      id: "infra",
      title: "Networks & Infra",
      rows: [
        { key: "infraArcs", label: "Infra Exposure Arcs", color: "#f43f5e", count: counts.event_entity_links ?? 0 },
        { key: "eventArcs", label: "Cluster Cooc Arcs", color: "#fbbf24", count: counts.event_links ?? 0 },
        { key: "infraCore", label: "Ports / Air / Refin.", color: "#38bdf8", count: coreInfraCnt, icon: ICONS.port.url },
        { key: "globalInfra", label: "Landings / SDR / Cam", color: "#22d3ee", count: globalInfraCnt, icon: ICONS.landing_point.url },
        { key: "powerPoints", label: "Power Plants", color: "#fde047", count: powerCnt, icon: ICONS.power_plant.url },
        { key: "cables", label: "Submarine Cables", color: "#22d3ee", count: vectorCounts.submarine_cable ?? 0 },
        { key: "pipelines", label: "Pipelines", color: "#f59e0b", count: vectorCounts.pipeline ?? 0 },
        { key: "zones", label: "Anchorages / Mil Zone", color: "#f43f5e", count: (vectorCounts.anchorage ?? 0) + (vectorCounts.military_zone ?? 0) },
        { key: "powerLines", label: "Power Lines", color: "#fde047", count: vectorCounts.power_line ?? 0 },
        { key: "transport", label: "Rail & Highways", color: "#a78bfa", count: (vectorCounts.rail ?? 0) + (vectorCounts.highway ?? 0) },
        { key: "h3Hex", label: "H3 r5 Density", color: "#38bdf8", count: events.length + tracks.length },
        { key: "aoiBox", label: "AOI Boundary", color: "#38bdf8", count: 1 },
      ],
    },
  ];

  return (
    <aside className="layer-dock glass" aria-label="Spatial layer controls">
      <div className="layer-dock-header">
        <span className="eyebrow" style={{ display: "flex", alignItems: "center", gap: 6, color: "var(--text-secondary)" }}>
          <Layers size={13} color="#38bdf8" />
          Layers &amp; Basemap
        </span>
        <button
          type="button"
          className="btn btn-xs btn-icon"
          onClick={() => setOpen(false)}
          title="Collapse layer dock"
        >
          <PanelLeftClose size={13} />
        </button>
      </div>

      <div className="layer-dock-body">
        {/* Basemap switcher */}
        <div style={{ display: "flex", flexDirection: "column", gap: 5 }}>
          <div className="segmented">
            {([
              ["dark", "Obsidian"],
              ["satellite", "Satellite"],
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
                  style={{
                    background: showLabelsOverlay ? "#38bdf8" : "transparent",
                    color: "#38bdf8",
                  }}
                />
                <span>Boundaries &amp; Place Labels</span>
              </span>
            </button>
          )}
        </div>

        {/* Sentinel-2 L2A Overlay Card */}
        <div className="s2-card">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <span className="eyebrow" style={{ color: "var(--accent-cyan-bright)" }}>
              Sentinel-2 L2A
            </span>
            {s2Scene && (
              <button
                type="button"
                className={`btn btn-xs ${s2Enabled ? "btn-active" : ""}`}
                style={{ height: 20, padding: "0 6px", fontSize: 9.5 }}
                onClick={() => setS2Enabled(!s2Enabled)}
              >
                {s2Enabled ? "ON" : "OFF"}
              </button>
            )}
          </div>
          {s2Scene ? (
            <>
              <div className="mono" style={{ fontSize: 10, color: "var(--text-secondary)" }}>
                {s2Scene.platform.toUpperCase()} · {s2Scene.acquisition_time.slice(0, 10)} ·{" "}
                {s2Scene.cloud_cover_pct?.toFixed(1) ?? "?"}% cloud
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <input
                  type="range"
                  className="range-slider"
                  min={0}
                  max={100}
                  value={Math.round(s2Opacity * 100)}
                  aria-label="Sentinel-2 overlay opacity"
                  onChange={(e) => setS2Opacity(Number(e.target.value) / 100)}
                />
                <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)", width: 28, textAlign: "right" }}>
                  {Math.round(s2Opacity * 100)}%
                </span>
              </div>
              <button
                type="button"
                className="btn btn-xs"
                style={{ justifyContent: "center" }}
                onClick={() => {
                  setSelection(null, false);
                  setInspectorTab("detail");
                  setInspectorOpen(true);
                  onInspectArtifact(s2Scene.artifact_id);
                }}
              >
                <FileCode2 size={11} />
                Scene Bronze SHA-256
              </button>
            </>
          ) : (
            <div style={{ fontSize: 10.5, color: "var(--text-muted)" }}>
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
                {isCol ? <ChevronRight size={12} /> : <ChevronDown size={12} />}
              </button>
              {!isCol &&
                sec.rows.map((r) => {
                  const on = layers[r.key];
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
                            color: r.color,
                          }}
                        />
                        {r.icon && <img src={r.icon} alt="" className="layer-icon-img" />}
                        <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {r.label}
                        </span>
                      </span>
                      <span className="layer-count">{r.count}</span>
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
