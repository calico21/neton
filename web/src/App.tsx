import { useState } from "react";
import { ShieldAlert } from "lucide-react";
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
import { useNetonData } from "./hooks/useNetonData";
import { useTerminalStore } from "./store/useTerminalStore";

export function App() {
  const workspace = useTerminalStore((s) => s.workspace);
  const selectedAoi = useTerminalStore((s) => s.selectedAoi);
  const hoverTooltip = useTerminalStore((s) => s.hoverTooltip);
  const [cubaDrawerOpen, setCubaDrawerOpen] = useState(false);

  const {
    loadAreaDossier,
    inspectArtifact,
    loadEntityDetail,
    jumpToBookmark,
    focusAlertOnGlobe,
    syncLive,
  } = useNetonData();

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
                {(selectedAoi === "cuba_caribbean_theater" ||
                  selectedAoi === "cuba_florida_strait") &&
                  !cubaDrawerOpen && (
                    <button
                      type="button"
                      className="btn btn-xs"
                      style={{
                        position: "absolute",
                        top: 10,
                        right: 48,
                        zIndex: 28,
                        background: "var(--bg-panel)",
                        border: "1px solid var(--border-subtle)",
                        color: "var(--text-primary)",
                      }}
                      onClick={() => setCubaDrawerOpen(true)}
                    >
                      <ShieldAlert size={12} color="#c93b43" />
                      Cuba Brief
                    </button>
                  )}
                <CubaTheaterDrawer
                  open={cubaDrawerOpen}
                  onClose={() => setCubaDrawerOpen(false)}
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
