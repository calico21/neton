import { AlertTriangle, ChevronDown, Loader2, Search, X } from "lucide-react";
import { CAMERA_PRESETS, type CameraPreset } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";

const QUICK_PIN_IDS = ["global", "gibraltar_wmed", "baltic_ais", "cuba_theater"];

export function TopHud() {
  const workspace = useTerminalStore((s) => s.workspace);
  const activePresetId = useTerminalStore((s) => s.activePresetId);
  const setSelectedAoi = useTerminalStore((s) => s.setSelectedAoi);
  const setActivePresetId = useTerminalStore((s) => s.setActivePresetId);
  const setGlobalScope = useTerminalStore((s) => s.setGlobalScope);
  const setViewState = useTerminalStore((s) => s.setViewState);
  const setWorkspace = useTerminalStore((s) => s.setWorkspace);
  const setCommandPaletteOpen = useTerminalStore((s) => s.setCommandPaletteOpen);

  const livePush = useTerminalStore((s) => s.livePush);
  const setLivePush = useTerminalStore((s) => s.setLivePush);
  const playing = useTerminalStore((s) => s.playing);
  const snapshot = useTerminalStore((s) => s.snapshot);
  const orbits = useTerminalStore((s) => s.orbits);
  const extraLayers = useTerminalStore((s) => s.extraLayers);
  const alerts = useTerminalStore((s) => s.alerts);
  const alertMeta = useTerminalStore((s) => s.alertMeta);
  const isFetching = useTerminalStore((s) => s.isFetching);
  const apiError = useTerminalStore((s) => s.apiError);
  const selection = useTerminalStore((s) => s.selection);
  const focusedAlert = useTerminalStore((s) => s.focusedAlert);
  const clearFocus = useTerminalStore((s) => s.clearFocus);
  const lockTk = useTerminalStore((s) => s.lockTk);

  const streamPaused = livePush && (lockTk || playing);
  const quickPins = CAMERA_PRESETS.filter((p) => QUICK_PIN_IDS.includes(p.id));

  const applyPreset = (p: CameraPreset) => {
    setSelectedAoi(p.aoi);
    setActivePresetId(p.id);
    setGlobalScope(p.global);
    setViewState(p.view);
  };

  const openskyCnt = snapshot?.tracks.filter((t) => t.kind === "aircraft").length ?? 0;
  const milCnt = extraLayers?.adsb_aircraft.filter((a) => a.is_military).length ?? 0;
  const seaCnt = snapshot?.tracks.filter((t) => t.kind === "vessel").length ?? 0;
  const kpVal = extraLayers?.space_weather?.kp_index;
  const kpColor =
    kpVal === undefined
      ? "var(--text-muted)"
      : kpVal >= 5
        ? "var(--sig-critical-soft)"
        : kpVal >= 4
          ? "var(--sig-amber-soft)"
          : "var(--text-secondary)";
  const criticalCount = alerts.filter(
    (a) => a.severity === "critical" && !a.suppressed_reason
  ).length;
  const activeV2 = alertMeta.activeV2;

  return (
    <header className="top-hud">
      <div className="hud-brand-text">
        <div className="hud-brand-title">
          <span className={streamPaused || lockTk ? "dot-replay" : livePush ? "dot-live" : "dot-idle"} />
          NETON
        </div>
        {workspace !== "globe" && (
          <div className="hud-brand-sub">
            {workspace.charAt(0).toUpperCase() + workspace.slice(1)}
          </div>
        )}
      </div>

      {workspace === "globe" && (
        <div className="preset-strip" role="tablist" aria-label="Camera presets">
          <div className="theater-select-wrap">
            <select
              className="theater-select"
              aria-label="Select theater"
              value={activePresetId ?? ""}
              onChange={(e) => {
                const found = CAMERA_PRESETS.find((p) => p.id === e.target.value);
                if (found) applyPreset(found);
              }}
            >
              {!activePresetId && <option value="">Theater</option>}
              {CAMERA_PRESETS.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.label}
                </option>
              ))}
            </select>
            <ChevronDown size={11} className="theater-select-icon" />
          </div>

          <span className="hud-sep" />

          {quickPins.map((p) => {
            const active = activePresetId === p.id;
            return (
              <button
                key={p.id}
                type="button"
                role="tab"
                aria-selected={active}
                className={`preset-tab ${active ? "active" : ""}`}
                onClick={() => applyPreset(p)}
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
        <Search size={12} />
        <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
          Search…
        </span>
        <span className="kbd-hint">⌘K</span>
      </button>

      {apiError && (
        <span className="error-strip" title={apiError}>
          <AlertTriangle size={11} />
          API
        </span>
      )}

      {(selection || focusedAlert) && (
        <button type="button" className="btn btn-xs btn-critical" onClick={clearFocus}>
          Clear Focus
          <X size={11} />
        </button>
      )}

      <div className="telemetry-strip">
        {isFetching && <Loader2 size={12} className="spin" color="#8fa0b3" />}
        <div className="tel-cell hide-md">
          <span className="tel-lbl">Air</span>
          <span className="tel-val">{openskyCnt}</span>
        </div>
        <div className="tel-cell hide-md">
          <span className="tel-lbl">Mil</span>
          <span
            className="tel-val"
            style={{ color: milCnt > 0 ? "var(--sig-amber-soft)" : "var(--text-muted)" }}
          >
            {milCnt}
          </span>
        </div>
        <div className="tel-cell hide-md">
          <span className="tel-lbl">Sea</span>
          <span className="tel-val">{seaCnt}</span>
        </div>
        <div className="tel-cell hide-lg">
          <span className="tel-lbl">Sat</span>
          <span className="tel-val">{orbits.length}</span>
        </div>
        <div
          className="tel-cell hide-md"
          title="NOAA SWPC Planetary K-index (Kp >= 5 suppresses EW alerts)"
        >
          <span className="tel-lbl">Kp</span>
          <span className="tel-val" style={{ color: kpColor }}>
            {kpVal !== undefined ? kpVal.toFixed(1) : "—"}
          </span>
        </div>

        <button
          type="button"
          className={`btn btn-xs ${
            streamPaused ? "btn-watch" : livePush ? "btn-active" : ""
          }`}
          title="Toggle real-time SSE /api/stream push (auto-pauses during historical replay)"
          onClick={() => setLivePush((v) => !v)}
        >
          <span
            className={
              streamPaused ? "dot-replay" : livePush ? "dot-live" : "dot-idle"
            }
          />
          {streamPaused ? "PAUSED" : livePush ? "LIVE" : "Stream"}
        </button>

        <button
          type="button"
          className={`btn btn-xs ${criticalCount > 0 ? "btn-critical" : ""}`}
          onClick={() => setWorkspace("signals")}
          title={`Active v2 alerts: ${activeV2} (legacy v1 pre-n_obs: ${alertMeta.legacyV1})`}
        >
          {criticalCount > 0 ? `${criticalCount} crit · ` : ""}
          {activeV2}
        </button>
      </div>
    </header>
  );
}
