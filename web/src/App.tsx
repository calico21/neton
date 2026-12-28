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
import { useNetonData } from "./hooks/useNetonData";
import { useTerminalStore } from "./store/useTerminalStore";

export function App() {
  const workspace = useTerminalStore((s) => s.workspace);
  const hoverTooltip = useTerminalStore((s) => s.hoverTooltip);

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
