import {
  Activity,
  Anchor,
  Cable,
  Database,
  Globe2,
  Map as MapIcon,
  Network,
  Plane,
  Radio,
  Route,
  Satellite,
  ShieldAlert,
  ShieldBan,
  Share2,
} from "lucide-react";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { BasemapMode, WorkspaceMode } from "../../types/api";

const BASEMAP_ORDER: BasemapMode[] = ["satellite", "dark", "offline"];

export function QuickLayerRail() {
  const workspace = useTerminalStore((s) => s.workspace);
  const setWorkspace = useTerminalStore((s) => s.setWorkspace);
  const basemap = useTerminalStore((s) => s.basemap);
  const setBasemap = useTerminalStore((s) => s.setBasemap);
  const layers = useTerminalStore((s) => s.layers);
  const toggleLayer = useTerminalStore((s) => s.toggleLayer);
  const alertFilter = useTerminalStore((s) => s.alertFilter);
  const cycleAlertFilter = useTerminalStore((s) => s.cycleAlertFilter);
  const layerDockOpen = useTerminalStore((s) => s.layerDockOpen);

  if (layerDockOpen) return null;

  const cycleBasemap = () => {
    const idx = BASEMAP_ORDER.indexOf(basemap);
    setBasemap(BASEMAP_ORDER[(idx + 1) % BASEMAP_ORDER.length]);
  };

  const basemapLabel =
    basemap === "satellite" ? "Satellite" : basemap === "dark" ? "Slate" : "Vector";
  const alertLabel =
    alertFilter === "critical"
      ? "Alerts: Critical only (click to cycle)"
      : alertFilter === "elevated"
        ? "Alerts: Elevated L2–L4 (click to cycle)"
        : "Alerts: All incl. quiet L1 dots (click to cycle)";

  const navItems: { id: WorkspaceMode; label: string; icon: typeof Globe2 }[] = [
    { id: "globe", label: "Globe (1)", icon: Globe2 },
    { id: "graph", label: "Network Graph (2)", icon: Network },
    { id: "signals", label: "Signals & Alerts (3)", icon: Activity },
    { id: "sources", label: "Source Registry (4)", icon: Database },
  ];

  const infraOn = layers.cables || layers.infraCore || layers.pipelines;
  const toggleInfraBundle = () => {
    const next = !infraOn;
    if (layers.cables !== next) toggleLayer("cables");
    if (layers.infraCore !== next) toggleLayer("infraCore");
  };

  const toggleButtons: {
    id: string;
    label: string;
    active: boolean;
    tone?: "critical" | "watch";
    icon: typeof Globe2;
    onClick: () => void;
  }[] = [
    {
      id: "basemap",
      label: `Basemap: ${basemapLabel} (click to switch)`,
      active: basemap === "satellite",
      icon: MapIcon,
      onClick: cycleBasemap,
    },
    {
      id: "airspace",
      label: `Closed Airspace / NOTAMs / CZIB (${layers.airspace ? "ON" : "OFF"})`,
      active: layers.airspace,
      tone: layers.airspace ? "critical" : undefined,
      icon: ShieldBan,
      onClick: () => toggleLayer("airspace"),
    },
    {
      id: "alerts",
      label: alertLabel,
      active: layers.alertBeacons,
      tone:
        alertFilter === "critical"
          ? "critical"
          : alertFilter === "elevated"
            ? "watch"
            : undefined,
      icon: ShieldAlert,
      onClick: () => {
        if (!layers.alertBeacons) toggleLayer("alertBeacons");
        else cycleAlertFilter();
      },
    },
    {
      id: "arcs",
      label: `Connections / Arcs (${layers.infraArcs ? "ON" : "OFF"})`,
      active: layers.infraArcs,
      icon: Share2,
      onClick: () => toggleLayer("infraArcs"),
    },
    {
      id: "maritime",
      label: `OFAC & AIS Maritime Vessels (${layers.ais ? "All AIS" : "OFAC only"})`,
      active: layers.ais,
      icon: Anchor,
      onClick: () => toggleLayer("ais"),
    },
    {
      id: "milair",
      label: `MIL / Tanker-ISR Air (${layers.adsbMil ? "ON" : "OFF"})`,
      active: layers.adsbMil,
      tone: layers.adsbMil ? "watch" : undefined,
      icon: Plane,
      onClick: () => toggleLayer("adsbMil"),
    },
    {
      id: "orbits",
      label: `Satellites SGP4 (${layers.orbits ? "ON" : "OFF"})`,
      active: layers.orbits,
      icon: Satellite,
      onClick: () => toggleLayer("orbits"),
    },
    {
      id: "infra",
      label: `Subsea Cables / Infra (${infraOn ? "ON" : "OFF"})`,
      active: infraOn,
      icon: Cable,
      onClick: toggleInfraBundle,
    },
    {
      id: "gpsjam",
      label: `GPSJam H3 Interference (${layers.gpsjam ? "ON" : "OFF"})`,
      active: layers.gpsjam,
      tone: layers.gpsjam ? "watch" : undefined,
      icon: Radio,
      onClick: () => toggleLayer("gpsjam"),
    },
    {
      id: "trails",
      label: `Track Trails (${layers.trails ? "ON" : "OFF"})`,
      active: layers.trails,
      icon: Route,
      onClick: () => toggleLayer("trails"),
    },
  ];

  return (
    <aside className="quick-rail" aria-label="Workspace and quick layer toggles">
      <div className="quick-rail-group">
        {navItems.map((it) => {
          const Icon = it.icon;
          const active = workspace === it.id;
          return (
            <button
              key={it.id}
              type="button"
              className={`qrail-btn ${active ? "active" : ""}`}
              title={it.label}
              aria-label={it.label}
              onClick={() => setWorkspace(it.id)}
            >
              <Icon size={14} strokeWidth={1.35} />
            </button>
          );
        })}
      </div>

      <span className="qrail-sep" />

      <div className="quick-rail-group">
        {toggleButtons.map((btn) => {
          const Icon = btn.icon;
          const cls = [
            "qrail-btn",
            btn.active ? "active" : "",
            btn.active && btn.tone === "critical" ? "tone-critical" : "",
            btn.active && btn.tone === "watch" ? "tone-watch" : "",
          ]
            .filter(Boolean)
            .join(" ");
          return (
            <button
              key={btn.id}
              type="button"
              className={cls}
              title={btn.label}
              aria-label={btn.label}
              aria-pressed={btn.active}
              onClick={btn.onClick}
            >
              <Icon size={14} strokeWidth={1.35} />
              {btn.active && <span className="qrail-dot" />}
            </button>
          );
        })}
      </div>
    </aside>
  );
}
