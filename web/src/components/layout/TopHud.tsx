import { useEffect, useState } from "react";
import { AlertTriangle, Layers, ListFilter, Search, X } from "lucide-react";
import { useTerminalStore } from "../../store/useTerminalStore";

function formatUtcClock(ms: number): string {
  return new Date(ms).toISOString().slice(11, 19) + " UTC";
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
  const apiError = useTerminalStore((s) => s.apiError);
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

  return (
    <header className="top-hud">
      {/* Left: Minimal geometric NETON wordmark + LIVE dot + UTC clock */}
      <div className="hud-left">
        <button
          type="button"
          className="hud-brand-btn"
          onClick={() => setWorkspace("globe")}
          title="NETON Global Intelligence Terminal"
        >
          <span className="hud-brand-title">NETON</span>
        </button>

        <button
          type="button"
          className="hud-live-btn"
          onClick={() => setLivePush((v) => !v)}
          title="Toggle live SSE /api/stream sync"
        >
          <span
            className={
              streamPaused ? "dot-replay" : livePush ? "dot-live" : "dot-idle"
            }
          />
          <span>{streamPaused ? "PAUSED" : livePush ? "LIVE" : "IDLE"}</span>
        </button>

        <span className="hud-clock mono">{formatUtcClock(clockMs)}</span>
      </div>

      {/* Center: Clean ⌘K search pill */}
      <button
        type="button"
        className="search-trigger"
        onClick={() => setCommandPaletteOpen(true)}
      >
        <Search size={12} strokeWidth={1.35} />
        <span className="search-placeholder">
          entities, vessels, coordinates, theaters…
        </span>
        <span className="kbd-hint">⌘K</span>
      </button>

      {/* Right: Compact KPIs + Watchlist / Layers toggle */}
      <div className="hud-right">
        {apiError && (
          <span className="error-strip" title={apiError}>
            <AlertTriangle size={11} strokeWidth={1.4} />
            API
          </span>
        )}

        {(selection || focusedAlert) && (
          <button type="button" className="btn btn-xs" onClick={clearFocus} title="Clear active focus (Esc)">
            <X size={11} strokeWidth={1.35} />
            Clear
          </button>
        )}

        <div className="telemetry-strip">
          <div className="tel-cell hide-md">
            <span className="tel-lbl">AIR</span>
            <span className="tel-val">{airCnt}</span>
          </div>
          <div className="tel-cell hide-md">
            <span className="tel-lbl">SEA</span>
            <span className="tel-val">{seaCnt}</span>
          </div>
          <div
            className="tel-cell hide-md"
            title="NOAA SWPC Planetary K-index (Kp >= 5 suppresses EW alerts)"
          >
            <span className="tel-lbl">KP</span>
            <span className="tel-val" style={{ color: kpColor }}>
              {kpVal !== undefined ? kpVal.toFixed(1) : "—"}
            </span>
          </div>

          <button
            type="button"
            className={`btn btn-xs ${criticalCount > 0 ? "btn-critical" : ""}`}
            onClick={() => setWorkspace("signals")}
            title={`Active alerts: ${activeV2} (${criticalCount} critical)`}
          >
            {criticalCount > 0 ? criticalCount : activeV2}
          </button>
        </div>

        <span className="hud-sep" />

        {workspace === "globe" && (
          <>
            <button
              type="button"
              className={`btn btn-xs ${watchlistOpen ? "btn-active" : ""}`}
              onClick={() => setWatchlistOpen(!watchlistOpen)}
              title="Toggle Global Pulse & Watchlist"
            >
              <ListFilter size={12} strokeWidth={1.35} />
              Watchlist
            </button>
            <button
              type="button"
              className={`btn btn-xs ${layerDockOpen ? "btn-active" : ""}`}
              onClick={() => setLayerDockOpen(!layerDockOpen)}
              title="Toggle Layers & Basemap"
            >
              <Layers size={12} strokeWidth={1.35} />
              Layers
            </button>
          </>
        )}
      </div>
    </header>
  );
}
