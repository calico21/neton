import { AlertTriangle, Loader2, Search, X } from "lucide-react";
import { CAMERA_PRESETS } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";

export function TopHud() {
  const workspace = useTerminalStore((s) => s.workspace);
  const selectedAoi = useTerminalStore((s) => s.selectedAoi);
  const globalScope = useTerminalStore((s) => s.globalScope);
  const setSelectedAoi = useTerminalStore((s) => s.setSelectedAoi);
  const setGlobalScope = useTerminalStore((s) => s.setGlobalScope);
  const setViewState = useTerminalStore((s) => s.setViewState);
  const setWorkspace = useTerminalStore((s) => s.setWorkspace);
  const setCommandPaletteOpen = useTerminalStore((s) => s.setCommandPaletteOpen);

  const snapshot = useTerminalStore((s) => s.snapshot);
  const orbits = useTerminalStore((s) => s.orbits);
  const extraLayers = useTerminalStore((s) => s.extraLayers);
  const alerts = useTerminalStore((s) => s.alerts);
  const health = useTerminalStore((s) => s.health);
  const isFetching = useTerminalStore((s) => s.isFetching);
  const apiError = useTerminalStore((s) => s.apiError);
  const selection = useTerminalStore((s) => s.selection);
  const focusedAlert = useTerminalStore((s) => s.focusedAlert);
  const clearFocus = useTerminalStore((s) => s.clearFocus);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const tK = useTerminalStore((s) => s.tK);
  const tV = useTerminalStore((s) => s.tV);

  const effectiveTk = lockTk ? tV : tK;
  const maxIngested = health?.data_bounds.max_ingested_at;
  const isLive =
    !maxIngested || Math.abs(new Date(effectiveTk).getTime() - new Date(maxIngested).getTime()) < 180_000;

  const openskyCnt = snapshot?.tracks.filter((t) => t.kind === "aircraft").length ?? 0;
  const milCnt = extraLayers?.adsb_aircraft.filter((a) => a.is_military).length ?? 0;
  const seaCnt = snapshot?.tracks.filter((t) => t.kind === "vessel").length ?? 0;
  const kpVal = extraLayers?.space_weather?.kp_index;
  const kpColor =
    kpVal === undefined ? "var(--text-muted)" : kpVal >= 5 ? "#f43f5e" : kpVal >= 4 ? "#fbbf24" : "#34d399";
  const criticalCount = alerts.filter((a) => a.severity === "critical" && !a.suppressed_reason).length;

  return (
    <header className="top-hud glass">
      <div className="hud-brand-text">
        <div className="hud-brand-title">
          <span className={isLive ? "dot-live" : "dot-replay"} />
          NETON
        </div>
        <div className="hud-brand-sub">
          {workspace === "globe"
            ? globalScope
              ? "GLOBAL SCOPE"
              : selectedAoi
            : workspace.toUpperCase()}
        </div>
      </div>

      {workspace === "globe" && (
        <div className="preset-strip" role="group" aria-label="Camera presets">
          {CAMERA_PRESETS.map((p) => {
            const active = p.global
              ? globalScope && (p.id === "global" || p.aoi === selectedAoi)
              : !globalScope && p.aoi === selectedAoi;
            return (
              <button
                key={p.id}
                type="button"
                className={`btn btn-xs ${active ? "btn-active" : ""}`}
                onClick={() => {
                  setSelectedAoi(p.aoi);
                  setGlobalScope(p.global);
                  setViewState(p.view);
                }}
              >
                {p.label}
              </button>
            );
          })}
        </div>
      )}

      <button
        type="button"
        className="search-trigger"
        onClick={() => setCommandPaletteOpen(true)}
      >
        <Search size={13} />
        <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
          Search entities, OFAC…
        </span>
        <span className="kbd-hint">⌘K</span>
      </button>

      {apiError && (
        <span className="error-strip" title={apiError}>
          <AlertTriangle size={12} />
          API
        </span>
      )}

      {(selection || focusedAlert) && (
        <button type="button" className="btn btn-xs btn-critical" onClick={clearFocus}>
          Clear Focus
          <X size={12} />
        </button>
      )}

      <div className="telemetry-strip">
        {isFetching && <Loader2 size={13} className="spin" color="#38bdf8" />}
        <div className="tel-cell">
          <span className="tel-lbl">Air</span>
          <span className="tel-val" style={{ color: "var(--signal-air)" }}>
            {openskyCnt}
          </span>
        </div>
        <div className="tel-cell">
          <span className="tel-lbl">Mil</span>
          <span className="tel-val" style={{ color: "var(--signal-mil)" }}>
            {milCnt}
          </span>
        </div>
        <div className="tel-cell">
          <span className="tel-lbl">Sea</span>
          <span className="tel-val" style={{ color: "var(--signal-sea)" }}>
            {seaCnt}
          </span>
        </div>
        <div className="tel-cell hide-md">
          <span className="tel-lbl">Sat</span>
          <span className="tel-val" style={{ color: "var(--signal-space)" }}>
            {orbits.length}
          </span>
        </div>
        <div className="tel-cell" title="NOAA SWPC Planetary K-index (Kp >= 5 suppresses EW alerts)">
          <span className="tel-lbl">Kp</span>
          <span className="tel-val" style={{ color: kpColor }}>
            {kpVal !== undefined ? kpVal.toFixed(1) : "—"}
          </span>
        </div>
        <button
          type="button"
          className={`btn btn-xs ${criticalCount > 0 ? "btn-critical" : ""}`}
          onClick={() => setWorkspace("signals")}
          title="Open Fusion Alerts & Signals Workspace"
        >
          {criticalCount > 0 ? `${criticalCount} Crit · ` : ""}
          {alerts.length} Alerts
        </button>
        <div className="tel-cell hide-md">
          <span className="tel-lbl">Query</span>
          <span className="tel-val" style={{ color: "var(--text-secondary)" }}>
            {snapshot ? `${Math.round(snapshot.meta.query_ms)}ms` : "—"}
          </span>
        </div>
      </div>
    </header>
  );
}
