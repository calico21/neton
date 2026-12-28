import { Globe2, ShieldAlert } from "lucide-react";
import { useEffect, useState } from "react";
import { GlobeViewport } from "./components/globe/GlobeViewport";
import { LayerDock } from "./components/globe/LayerDock";
import { NetworkWorkspace } from "./components/graph/NetworkWorkspace";
import { InspectorPanel } from "./components/inspector/InspectorPanel";
import { NavRail } from "./components/layout/NavRail";
import { TimeBar } from "./components/layout/TimeBar";
import { TopHud } from "./components/layout/TopHud";
import { CommandPalette } from "./components/search/CommandPalette";
import { SignalsWorkspace } from "./components/signals/SignalsWorkspace";
import { SourcesWorkspace } from "./components/sources/SourcesWorkspace";
import { CubaTheaterDrawer } from "./components/theater/CubaTheaterDrawer";
import { GlobalWatchlistDrawer } from "./components/theater/GlobalWatchlistDrawer";
import { useNetonData } from "./hooks/useNetonData";
import { useTerminalStore } from "./store/useTerminalStore";

export function App() {
  const workspace = useTerminalStore((s) => s.workspace);
  const selectedAoi = useTerminalStore((s) => s.selectedAoi);
  const hoverTooltip = useTerminalStore((s) => s.hoverTooltip);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const playing = useTerminalStore((s) => s.playing);
  const [cubaDrawerOpen, setCubaDrawerOpen] = useState(false);
  const [watchlistOpen, setWatchlistOpen] = useState(false);
  const [livePush, setLivePush] = useState(false);
  const [streamTick, setStreamTick] = useState(0);

  const {
    loadAreaDossier,
    inspectArtifact,
    loadEntityDetail,
    jumpToBookmark,
    focusAlertOnGlobe,
    syncLive,
  } = useNetonData();

  const streamPaused = livePush && (lockTk || playing);

  useEffect(() => {
    if (!livePush || streamPaused) return;
    const es = new EventSource("/api/stream");
    es.addEventListener("delta", () => {
      setStreamTick((n) => n + 1);
      syncLive();
    });
    return () => {
      es.close();
    };
  }, [livePush, streamPaused, syncLive]);

  return (
    <div className="terminal-shell">
      <NavRail />

      <div className="terminal-column">
        <TopHud />

        <div className="terminal-body">
          {workspace === "globe" && (
            <>
              <LayerDock onInspectArtifact={(sha) => void inspectArtifact(sha)} />
              <div className="terminal-center">
                <GlobeViewport
                  onEmptyClick={(lat, lon) => void loadAreaDossier(lat, lon)}
                  onFocusAlert={focusAlertOnGlobe}
                />
                <div
                  style={{
                    position: "absolute",
                    top: 10,
                    right: watchlistOpen ? 432 : cubaDrawerOpen ? 432 : 48,
                    zIndex: 28,
                    display: "flex",
                    gap: 6,
                    transition: "right 140ms ease",
                  }}
                >
                  <button
                    type="button"
                    className="btn btn-xs"
                    style={{
                      background: streamPaused
                        ? "rgba(199,138,46,0.16)"
                        : livePush
                          ? "rgba(111,158,126,0.2)"
                          : "var(--bg-panel)",
                      border: `1px solid ${
                        streamPaused
                          ? "#c78a2e"
                          : livePush
                            ? "#6f9e7e"
                            : "var(--border-subtle)"
                      }`,
                      color: streamPaused
                        ? "#dfb05d"
                        : livePush
                          ? "#8fbf9f"
                          : "var(--text-secondary)",
                    }}
                    title="Toggle real-time SSE /api/stream push (auto-pauses during historical replay)"
                    onClick={() => setLivePush((v) => !v)}
                  >
                    <span
                      style={{
                        width: 6,
                        height: 6,
                        borderRadius: "50%",
                        background: streamPaused
                          ? "#c78a2e"
                          : livePush
                            ? "#6f9e7e"
                            : "#6b7280",
                      }}
                    />
                    {streamPaused ? "PAUSED" : livePush ? "LIVE" : "Stream"}
                  </button>
                  {!watchlistOpen && (
                    <button
                      type="button"
                      className="btn btn-xs"
                      style={{
                        background: "var(--bg-panel)",
                        border: "1px solid var(--border-subtle)",
                        color: "var(--text-primary)",
                      }}
                      onClick={() => {
                        setCubaDrawerOpen(false);
                        setWatchlistOpen(true);
                      }}
                    >
                      <Globe2 size={12} color="#9aa3ae" />
                      Watchlist
                    </button>
                  )}
                  {(selectedAoi === "cuba_caribbean_theater" ||
                    selectedAoi === "cuba_florida_strait") &&
                    !cubaDrawerOpen && (
                      <button
                        type="button"
                        className="btn btn-xs"
                        style={{
                          background: "var(--bg-panel)",
                          border: "1px solid var(--border-subtle)",
                          color: "var(--text-primary)",
                        }}
                        onClick={() => {
                          setWatchlistOpen(false);
                          setCubaDrawerOpen(true);
                        }}
                      >
                        <ShieldAlert size={12} color="#c93b43" />
                        Cuba Brief
                      </button>
                    )}
                </div>
                <CubaTheaterDrawer
                  open={cubaDrawerOpen}
                  onClose={() => setCubaDrawerOpen(false)}
                  onInspectArtifact={(sha) => void inspectArtifact(sha)}
                />
                <GlobalWatchlistDrawer
                  open={watchlistOpen}
                  onClose={() => setWatchlistOpen(false)}
                  refreshTick={streamTick}
                  onInspectArtifact={(sha) => void inspectArtifact(sha)}
                />
              </div>
            </>
          )}

          {workspace === "graph" && <NetworkWorkspace />}

          {workspace === "signals" && (
            <SignalsWorkspace
              onFocusAlert={focusAlertOnGlobe}
              onInspectArtifact={(sha) => void inspectArtifact(sha)}
            />
          )}

          {workspace === "sources" && <SourcesWorkspace />}

          <InspectorPanel
            onInspectArtifact={(sha, opts) => void inspectArtifact(sha, opts)}
            onLoadEntityDetail={(id) => void loadEntityDetail(id)}
          />
        </div>

        <TimeBar onJumpBookmark={jumpToBookmark} onSyncLive={syncLive} />
      </div>

      <CommandPalette
        onJumpBookmark={jumpToBookmark}
        onFocusAlert={focusAlertOnGlobe}
        onLoadEntityDetail={(id) => void loadEntityDetail(id)}
      />

      {hoverTooltip && (
        <div
          className="hover-tooltip"
          style={{
            left: Math.min(window.innerWidth - 300, hoverTooltip.x + 12),
            top: Math.min(window.innerHeight - 90, hoverTooltip.y + 12),
          }}
        >
          {hoverTooltip.text}
        </div>
      )}
    </div>
  );
}
