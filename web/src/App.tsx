import { Globe2, ShieldAlert } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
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
  const livePush = useTerminalStore((s) => s.livePush);
  const streamTick = useTerminalStore((s) => s.streamTick);
  const bumpStreamTick = useTerminalStore((s) => s.bumpStreamTick);

  const [cubaDrawerOpen, setCubaDrawerOpen] = useState(false);
  const [watchlistOpen, setWatchlistOpen] = useState(false);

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
      bumpStreamTick();
      syncLive(true);
    });
    return () => {
      es.close();
    };
  }, [livePush, streamPaused, bumpStreamTick, syncLive]);

  const handleLoadEntityDetail = useCallback(
    (id: string) => {
      void loadEntityDetail(id);
    },
    [loadEntityDetail]
  );

  const handleInspectArtifact = useCallback(
    (sha: string, opts?: { csvRow?: number; featureIndex?: number }) => {
      void inspectArtifact(sha, opts);
    },
    [inspectArtifact]
  );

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
                  {!watchlistOpen && (
                    <button
                      type="button"
                      className="btn btn-xs"
                      style={{
                        background: "rgba(14, 17, 21, 0.88)",
                        border: "1px solid var(--border-subtle)",
                        color: "var(--text-primary)",
                      }}
                      onClick={() => {
                        setCubaDrawerOpen(false);
                        setWatchlistOpen(true);
                      }}
                    >
                      <Globe2 size={12} color="#8fa0b3" />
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
                          background: "rgba(14, 17, 21, 0.88)",
                          border: "1px solid var(--border-subtle)",
                          color: "var(--text-primary)",
                        }}
                        onClick={() => {
                          setWatchlistOpen(false);
                          setCubaDrawerOpen(true);
                        }}
                      >
                        <ShieldAlert size={12} color="#d1434b" />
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
            onInspectArtifact={handleInspectArtifact}
            onLoadEntityDetail={handleLoadEntityDetail}
          />
        </div>

        <TimeBar onJumpBookmark={jumpToBookmark} onSyncLive={() => syncLive(false)} />
      </div>

      <CommandPalette
        onJumpBookmark={jumpToBookmark}
        onFocusAlert={focusAlertOnGlobe}
        onLoadEntityDetail={handleLoadEntityDetail}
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
