import { ShieldAlert } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { GlobeViewport } from "./components/globe/GlobeViewport";
import { LayerDock } from "./components/globe/LayerDock";
import { NetworkWorkspace } from "./components/graph/NetworkWorkspace";
import { InspectorPanel } from "./components/inspector/InspectorPanel";
import { TargetDossierCard } from "./components/inspector/TargetDossierCard";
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
  const watchlistOpen = useTerminalStore((s) => s.watchlistOpen);
  const setWatchlistOpen = useTerminalStore((s) => s.setWatchlistOpen);

  const [cubaDrawerOpen, setCubaDrawerOpen] = useState(false);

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
            <div className="terminal-center">
              <GlobeViewport
                onEmptyClick={(lat, lon) => void loadAreaDossier(lat, lon)}
                onFocusAlert={focusAlertOnGlobe}
              />

              {/* Floating LayerDock — collapsed by default on landing */}
              <LayerDock onInspectArtifact={(sha) => handleInspectArtifact(sha)} />

              {/* Sleek floating Target Dossier card (smart progressive disclosure) */}
              <TargetDossierCard
                onFocusAlert={focusAlertOnGlobe}
                onInspectArtifact={(sha) => handleInspectArtifact(sha)}
                onOpenWatchlist={() => {
                  setCubaDrawerOpen(false);
                  setWatchlistOpen(true);
                }}
              />

              {/* Cuba theater contextual trigger only inside Cuba AOI */}
              {(selectedAoi === "cuba_caribbean_theater" ||
                selectedAoi === "cuba_florida_strait") &&
                !cubaDrawerOpen &&
                !watchlistOpen && (
                  <button
                    type="button"
                    className="btn btn-xs cuba-brief-fab"
                    onClick={() => {
                      setWatchlistOpen(false);
                      setCubaDrawerOpen(true);
                    }}
                  >
                    <ShieldAlert size={11} strokeWidth={1.35} color="#C93B43" />
                    Cuba Brief
                  </button>
                )}

              <CubaTheaterDrawer
                open={cubaDrawerOpen}
                onClose={() => setCubaDrawerOpen(false)}
                onInspectArtifact={(sha) => handleInspectArtifact(sha)}
              />
              <GlobalWatchlistDrawer
                open={watchlistOpen}
                onClose={() => setWatchlistOpen(false)}
                refreshTick={streamTick}
                onInspectArtifact={(sha) => handleInspectArtifact(sha)}
              />
            </div>
          )}

          {workspace === "graph" && <NetworkWorkspace />}

          {workspace === "signals" && (
            <SignalsWorkspace
              onFocusAlert={focusAlertOnGlobe}
              onInspectArtifact={(sha) => handleInspectArtifact(sha)}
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
