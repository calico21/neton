import { ShieldAlert } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { GlobeViewport } from "./components/globe/GlobeViewport";
import { LayerDock } from "./components/globe/LayerDock";
import { QuickLayerRail } from "./components/globe/QuickLayerRail";
import { NetworkWorkspace } from "./components/graph/NetworkWorkspace";
import { InspectorPanel } from "./components/inspector/InspectorPanel";
import { TargetDossierCard } from "./components/inspector/TargetDossierCard";
import { TimeBar } from "./components/layout/TimeBar";
import { TopHud } from "./components/layout/TopHud";
import { CommandPalette } from "./components/search/CommandPalette";
import { SignalsWorkspace } from "./components/signals/SignalsWorkspace";
import { SourcesWorkspace } from "./components/sources/SourcesWorkspace";
import { OmniscienceWorkspace } from "./components/omniscience/OmniscienceWorkspace";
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
  const layerDockOpen = useTerminalStore((s) => s.layerDockOpen);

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
    <div className="spatial-root">
      {/* Floating translucent top bar (zero permanent sidebar) */}
      <TopHud />

      {/* Full-bleed viewport */}
      <main className={`spatial-stage ${workspace !== "globe" ? "with-subpage-pad" : ""}`}>
        {workspace === "globe" && (
          <div className="globe-stage">
            <GlobeViewport
              onEmptyClick={(lat, lon) => void loadAreaDossier(lat, lon)}
              onFocusAlert={focusAlertOnGlobe}
            />

            {/* Left slim quick-toggle icon rail */}
            <QuickLayerRail />

            {/* Collapsible floating LayerDock (hidden by default) */}
            <LayerDock onInspectArtifact={(sha) => handleInspectArtifact(sha)} />

            {/* Single sleek floating Target Dossier card when something matters */}
            <TargetDossierCard
              onFocusAlert={focusAlertOnGlobe}
              onInspectArtifact={(sha) => handleInspectArtifact(sha)}
              onOpenWatchlist={() => {
                setCubaDrawerOpen(false);
                setWatchlistOpen(true);
              }}
            />

            {/* Contextual Cuba Brief button only inside Cuba theater */}
            {(selectedAoi === "cuba_caribbean_theater" ||
              selectedAoi === "cuba_florida_strait") &&
              !cubaDrawerOpen &&
              !watchlistOpen &&
              !layerDockOpen && (
                <button
                  type="button"
                  className="btn btn-xs cuba-brief-fab"
                  onClick={() => {
                    setWatchlistOpen(false);
                    setCubaDrawerOpen(true);
                  }}
                >
                  <ShieldAlert size={11} strokeWidth={1.25} color="#D13D45" />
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

        {workspace === "omniscience" && <OmniscienceWorkspace />}

        <InspectorPanel
          onInspectArtifact={handleInspectArtifact}
          onLoadEntityDetail={handleLoadEntityDetail}
        />
      </main>

      {/* Ultra-slim floating bottom timeline capsule */}
      <TimeBar onJumpBookmark={jumpToBookmark} onSyncLive={() => syncLive(false)} />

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
