import { useEffect, useState } from "react";
import {
  Activity,
  Database,
  Globe2,
  Layers,
  ListFilter,
  Network,
  Radar,
  Search,
  X,
} from "lucide-react";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { WorkspaceMode } from "../../types/api";

function formatUtcClock(ms: number): string {
  return new Date(ms).toISOString().slice(0, 19).replace("T", " ") + " UTC";
}

export function TopHud() {
  const [clockMs, setClockMs] = useState(() => Date.now());

  useEffect(() => {
    const id = window.setInterval(() => setClockMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);

  const workspace = useTerminalStore((s) => s.workspace);
  const setWorkspace = useTerminalStore((s) => s.setWorkspace);
  const setCommandPaletteOpen = useTerminalStore((s) => s.setCommandPaletteOpen);

  const livePush = useTerminalStore((s) => s.livePush);
  const setLivePush = useTerminalStore((s) => s.setLivePush);
  const playing = useTerminalStore((s) => s.playing);
  const lockTk = useTerminalStore((s) => s.lockTk);

  const layerDockOpen = useTerminalStore((s) => s.layerDockOpen);
  const setLayerDockOpen = useTerminalStore((s) => s.setLayerDockOpen);
  const watchlistOpen = useTerminalStore((s) => s.watchlistOpen);
  const setWatchlistOpen = useTerminalStore((s) => s.setWatchlistOpen);

  const snapshot = useTerminalStore((s) => s.snapshot);
  const extraLayers = useTerminalStore((s) => s.extraLayers);
  const alerts = useTerminalStore((s) => s.alerts);
  const alertMeta = useTerminalStore((s) => s.alertMeta);
  const selection = useTerminalStore((s) => s.selection);
  const focusedAlert = useTerminalStore((s) => s.focusedAlert);
  const clearFocus = useTerminalStore((s) => s.clearFocus);

  const streamPaused = livePush && (lockTk || playing);
  const airCnt =
    (snapshot?.tracks.filter((t) => t.kind === "aircraft").length ?? 0) +
    (extraLayers?.adsb_aircraft.length ?? 0);
  const seaCnt = snapshot?.tracks.filter((t) => t.kind === "vessel").length ?? 0;
  const kpVal = extraLayers?.space_weather?.kp_index;
  const kpColor =
    kpVal === undefined
      ? "var(--text-muted)"
      : kpVal >= 5
        ? "var(--sig-critical-soft)"
        : kpVal >= 4
          ? "var(--sig-amber-soft)"
          : "var(--text-primary)";

  const criticalCount = alerts.filter(
    (a) => a.severity === "critical" && !a.suppressed_reason
  ).length;
  const activeV2 = alertMeta.activeV2;

  const navItems: { id: WorkspaceMode; label: string; icon: typeof Globe2 }[] = [
    { id: "globe", label: "Globe (1)", icon: Globe2 },
    { id: "graph", label: "Graph (2)", icon: Network },
    { id: "signals", label: "Signals (3)", icon: Activity },
    { id: "sources", label: "Sources (4)", icon: Database },
    { id: "omniscience", label: "Omniscience v4 (5)", icon: Radar },
  ];

  return (
    <header className="floating-top-bar">
      {/* Left: Geometric NETON wordmark + live dot + UTC clock */}
      <div className="fbar-left">
        <button
          type="button"
          className="fbar-brand"
          onClick={() => setWorkspace("globe")}
          title="NETON Spatial Instrument"
        >
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
            <path d="M4 8V5H7M17 5H20V8M20 16V19H17M7 19H4V16" stroke="#7A8494" strokeWidth="1.25" strokeLinecap="round" />
            <circle cx="12" cy="12" r="2.2" fill="#E6EAF0" />
            <circle cx="12" cy="12" r="5.5" stroke="#E6EAF0" strokeWidth="0.9" strokeOpacity="0.45" />
          </svg>
          <span className="fbar-wordmark">NETON</span>
        </button>

        <button
          type="button"
          className="fbar-live-toggle"
          onClick={() => setLivePush((v) => !v)}
          title="Toggle live SSE /api/stream sync"
        >
          <span className={streamPaused ? "dot-replay" : livePush ? "dot-live" : "dot-idle"} />
          <span className="mono">{formatUtcClock(clockMs)}</span>
        </button>
      </div>

      {/* Center: Compact rounded ⌘K search pill */}
      <button
        type="button"
        className="fbar-search"
        onClick={() => setCommandPaletteOpen(true)}
      >
        <Search size={12} strokeWidth={1.25} />
        <span className="fbar-search-text">
          Search target, vessel, aircraft, airspace…
        </span>
        <span className="fbar-kbd mono">⌘K</span>
      </button>

      {/* Right: Quiet tabular KPIs + minimal icon toggles */}
      <div className="fbar-right">
        {(selection || focusedAlert) && (
          <button
            type="button"
            className="fbar-icon-btn"
            onClick={clearFocus}
            title="Clear active focus (Esc)"
            aria-label="Clear focus"
          >
            <X size={13} strokeWidth={1.25} />
          </button>
        )}

        <div className="fbar-kpis hide-md">
          <div className="fbar-kpi">
            <span className="fbar-kpi-lbl">AIR</span>
            <span className="fbar-kpi-val mono">{airCnt}</span>
          </div>
          <div className="fbar-kpi">
            <span className="fbar-kpi-lbl">SEA</span>
            <span className="fbar-kpi-val mono">{seaCnt}</span>
          </div>
          <div className="fbar-kpi">
            <span className="fbar-kpi-lbl">KP</span>
            <span className="fbar-kpi-val mono" style={{ color: kpColor }}>
              {kpVal !== undefined ? kpVal.toFixed(1) : "—"}
            </span>
          </div>
          <button
            type="button"
            className={`fbar-alert-chip mono ${criticalCount > 0 ? "critical" : ""}`}
            onClick={() => setWorkspace("signals")}
            title={`${criticalCount} critical · ${activeV2} active alerts`}
          >
            {criticalCount > 0 ? `${criticalCount} CRIT` : `${activeV2}`}
          </button>
        </div>

        <span className="fbar-sep" />

        {/* Subtle workspace switch icons (replaces permanent left sidebar) */}
        <div className="fbar-ws-group">
          {navItems.map((it) => {
            const Icon = it.icon;
            const active = workspace === it.id;
            return (
              <button
                key={it.id}
                type="button"
                className={`fbar-icon-btn ${active ? "active" : ""}`}
                onClick={() => setWorkspace(it.id)}
                title={it.label}
                aria-label={it.label}
              >
                <Icon size={13} strokeWidth={1.25} />
              </button>
            );
          })}
        </div>

        {workspace === "globe" && (
          <>
            <span className="fbar-sep" />
            <button
              type="button"
              className={`fbar-icon-btn ${watchlistOpen ? "active" : ""}`}
              onClick={() => setWatchlistOpen(!watchlistOpen)}
              title="Watchlist & Global Pulse"
              aria-label="Toggle watchlist"
            >
              <ListFilter size={13} strokeWidth={1.25} />
            </button>
            <button
              type="button"
              className={`fbar-icon-btn ${layerDockOpen ? "active" : ""}`}
              onClick={() => setLayerDockOpen(!layerDockOpen)}
              title="Layers & Basemap"
              aria-label="Toggle layers"
            >
              <Layers size={13} strokeWidth={1.25} />
            </button>
          </>
        )}
      </div>
    </header>
  );
}
