import { useCallback, useEffect, useState } from "react";
import {
  fetchV4Dossier,
  fetchV4Graph,
  fetchV4QuantAblation,
  fetchV4ShadowLedger,
  fetchV4WorldState,
  simulateV4WhatIf,
  type V4DossierResponse,
  type V4GraphResponse,
  type V4QuantAblationResponse,
  type V4ShadowLedgerResponse,
  type V4WhatIfResponse,
  type V4WorldStateResponse,
} from "../../api/v4";
import { BitemporalScrubber } from "./BitemporalScrubber";
import { CausalGraphSigma } from "./CausalGraphSigma";
import { HypothesisACHPanel } from "./HypothesisACHPanel";
import { ShadowQuantPanel } from "./ShadowQuantPanel";
import { TacticalMapDeck } from "./TacticalMapDeck";
import { WhatIfBranchDrawer } from "./WhatIfBranchDrawer";

const AOI_CHOICES = [
  "CHOKEPOINT_HORMUZ",
  "CHOKEPOINT_TAIWAN_STRAIT",
  "CHOKEPOINT_SUEZ_BAB",
  "cuba_florida_strait",
];

export function OmniscienceWorkspace() {
  const [tV, setTV] = useState<string>(() => new Date().toISOString());
  const [tK, setTK] = useState<string>(() => new Date().toISOString());
  const [channelFilter, setChannelFilter] = useState<string>("ALL");
  const [aoiId, setAoiId] = useState<string>("CHOKEPOINT_HORMUZ");
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>("CHOKEPOINT_HORMUZ");
  const [shockMagnitude, setShockMagnitude] = useState<number>(1.0);
  const [dampingGamma, setDampingGamma] = useState<number>(0.65);

  const [wsStatus, setWsStatus] = useState<"connecting" | "live" | "offline">("connecting");
  const [worldState, setWorldState] = useState<V4WorldStateResponse | null>(null);
  const [graphData, setGraphData] = useState<V4GraphResponse | null>(null);
  const [dossier, setDossier] = useState<V4DossierResponse | null>(null);
  const [ablation, setAblation] = useState<V4QuantAblationResponse | null>(null);
  const [shadow, setShadow] = useState<V4ShadowLedgerResponse | null>(null);

  const [whatIfLoading, setWhatIfLoading] = useState(false);
  const [whatIfError, setWhatIfError] = useState<string | null>(null);
  const [whatIfResult, setWhatIfResult] = useState<V4WhatIfResponse | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  const loadSnapshot = useCallback(async () => {
    setLoadError(null);
    try {
      const [ws, gr, dos] = await Promise.all([
        fetchV4WorldState(tV, tK),
        fetchV4Graph(tV, tK, channelFilter),
        fetchV4Dossier(aoiId, tV, tK),
      ]);
      setWorldState(ws);
      setGraphData(gr);
      setDossier(dos);
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : "Failed to fetch v4 snapshot");
    }
  }, [tV, tK, channelFilter, aoiId]);

  const loadQuant = useCallback(async () => {
    try {
      const [ab, sh] = await Promise.all([fetchV4QuantAblation(), fetchV4ShadowLedger()]);
      setAblation(ab);
      setShadow(sh);
    } catch {
      // leave empty gracefully
    }
  }, []);

  useEffect(() => {
    void loadSnapshot();
  }, [loadSnapshot]);

  useEffect(() => {
    void loadQuant();
  }, [loadQuant]);

  // Lightweight live WebSocket heartbeat/delta stream
  useEffect(() => {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${window.location.host}/api/v4/stream`;
    let socket: WebSocket | null = null;
    try {
      socket = new WebSocket(wsUrl);
      setWsStatus("connecting");
      socket.onopen = () => setWsStatus("live");
      socket.onclose = () => setWsStatus("offline");
      socket.onerror = () => setWsStatus("offline");
      socket.onmessage = (evt) => {
        try {
          const msg = JSON.parse(String(evt.data)) as { type?: string };
          if (msg.type === "delta") {
            void loadSnapshot();
          }
        } catch {
          // ignore malformed frame
        }
      };
    } catch {
      setWsStatus("offline");
    }
    return () => {
      if (socket && socket.readyState <= WebSocket.OPEN) {
        socket.close();
      }
    };
  }, [loadSnapshot]);

  const runScenario = useCallback(
    async (scenarioId: string) => {
      setWhatIfLoading(true);
      setWhatIfError(null);
      try {
        const res = await simulateV4WhatIf({
          scenario_id: scenarioId,
          t_v: tV,
          t_k: tK,
          damping_gamma: dampingGamma,
          persist: false,
        });
        setWhatIfResult(res);
      } catch (err) {
        setWhatIfError(err instanceof Error ? err.message : "Simulation failed");
      } finally {
        setWhatIfLoading(false);
      }
    },
    [tV, tK, dampingGamma]
  );

  const runCustomShock = useCallback(
    async (nodeId?: string) => {
      const target = nodeId ?? selectedNodeId;
      if (!target) return;
      setSelectedNodeId(target);
      setWhatIfLoading(true);
      setWhatIfError(null);
      try {
        const res = await simulateV4WhatIf({
          initial_shocks: { [target]: shockMagnitude },
          t_v: tV,
          t_k: tK,
          damping_gamma: dampingGamma,
          persist: false,
        });
        setWhatIfResult(res);
      } catch (err) {
        setWhatIfError(err instanceof Error ? err.message : "Custom shock failed");
      } finally {
        setWhatIfLoading(false);
      }
    },
    [selectedNodeId, shockMagnitude, tV, tK, dampingGamma]
  );

  const deltaX = whatIfResult?.delta_x ?? {};

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        width: "100%",
        height: "100%",
        background: "var(--bg-canvas)",
        color: "var(--text-primary)",
        overflow: "hidden",
      }}
    >
      <BitemporalScrubber
        tV={tV}
        tK={tK}
        onChange={(nextTv, nextTk) => {
          setTV(nextTv);
          setTK(nextTk);
        }}
        wsStatus={wsStatus}
        counts={worldState?.counts}
      />

      {loadError && (
        <div
          className="mono"
          style={{
            padding: "4px 14px",
            fontSize: 10,
            background: "var(--sig-critical-bg)",
            color: "var(--sig-critical-soft)",
            borderBottom: "1px solid var(--border-critical)",
          }}
        >
          API v4 WARNING: {loadError}
        </div>
      )}

      {/* Command Grid: Top Row (Map | Causal Graph | What-If Drawer), Bottom Row (ACH | Quant/Shadow) */}
      <div
        style={{
          flex: 1,
          display: "grid",
          gridTemplateColumns: "1.1fr 1.25fr 0.9fr",
          gridTemplateRows: "minmax(300px, 1.15fr) minmax(240px, 0.9fr)",
          gap: 8,
          padding: 8,
          overflow: "auto",
          minHeight: 0,
        }}
      >
        <div style={{ minHeight: 280 }}>
          <TacticalMapDeck
            worldState={worldState}
            deltaX={deltaX}
            selectedEntityId={selectedNodeId}
            onSelectEntity={(id) => void runCustomShock(id)}
          />
        </div>

        <div style={{ minHeight: 280 }}>
          <CausalGraphSigma
            graphData={graphData}
            channelFilter={channelFilter}
            onChannelChange={setChannelFilter}
            deltaX={deltaX}
            selectedNodeId={selectedNodeId}
            onNodeClick={(id) => void runCustomShock(id)}
          />
        </div>

        <div style={{ minHeight: 280 }}>
          <WhatIfBranchDrawer
            selectedNodeId={selectedNodeId}
            shockMagnitude={shockMagnitude}
            onShockMagnitudeChange={setShockMagnitude}
            dampingGamma={dampingGamma}
            onDampingGammaChange={setDampingGamma}
            loading={whatIfLoading}
            error={whatIfError}
            result={whatIfResult}
            onRunScenario={(id) => void runScenario(id)}
            onRunCustomShock={() => void runCustomShock()}
          />
        </div>

        <div style={{ gridColumn: "1 / 2", minHeight: 220 }}>
          <HypothesisACHPanel
            dossier={dossier}
            aoiId={aoiId}
            onAoiChange={setAoiId}
            availableAois={AOI_CHOICES}
          />
        </div>

        <div style={{ gridColumn: "2 / 4", minHeight: 220 }}>
          <ShadowQuantPanel ablation={ablation} shadow={shadow} />
        </div>
      </div>
    </div>
  );
}
