import Graph from "graphology";
import { useEffect, useRef } from "react";
import Sigma, { DEFAULT_STYLES } from "sigma";
import type { V4GraphResponse } from "../../api/v4";

const CHANNEL_FILTERS = [
  "ALL",
  "supply_volume",
  "input_cost",
  "revenue_demand",
  "regulatory_access",
  "liquidity_funding",
  "physical_proximity",
] as const;

const CHANNEL_COLORS: Record<string, string> = {
  supply_volume: "#e0b262",
  input_cost: "#e36f75",
  revenue_demand: "#93b7e8",
  regulatory_access: "#c49ad6",
  liquidity_funding: "#7ec8a3",
  physical_proximity: "#a4aebc",
  epistemic: "#7a8494",
  CONTRADICTS: "#d13d45",
};

function shockColor(delta: number, objectType: string): string {
  if (Math.abs(delta) > 1e-4) {
    if (delta >= 0.45) return "#d13d45";
    if (delta >= 0.2) return "#e36f75";
    if (delta >= 0.05) return "#e0b262";
    if (delta < 0) return "#7fa8d8";
    return "#cfd6e0";
  }
  switch (objectType) {
    case "Chokepoint":
      return "#e0b262";
    case "MarketInstrument":
      return "#7ec8a3";
    case "Organization":
      return "#b6c0ce";
    case "Facility":
      return "#e6eaf0";
    default:
      return "#7a8494";
  }
}

interface CausalGraphSigmaProps {
  graphData: V4GraphResponse | null;
  channelFilter: string;
  onChannelChange: (ch: string) => void;
  deltaX?: Record<string, number>;
  selectedNodeId?: string | null;
  onNodeClick?: (nodeId: string) => void;
}

export function CausalGraphSigma({
  graphData,
  channelFilter,
  onChannelChange,
  deltaX = {},
  selectedNodeId,
  onNodeClick,
}: CausalGraphSigmaProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const sigmaRef = useRef<Sigma | null>(null);
  const onNodeClickRef = useRef(onNodeClick);
  onNodeClickRef.current = onNodeClick;

  useEffect(() => {
    const container = containerRef.current;
    if (!container || !graphData) return;

    const graph = new Graph({ multi: true, type: "directed" });
    const nodes = graphData.nodes;
    const count = Math.max(nodes.length, 1);

    // Deterministic layered/radial layout grouped by object_type (stable across re-renders)
    const groups = new Map<string, typeof nodes>();
    for (const n of nodes) {
      const arr = groups.get(n.object_type) ?? [];
      arr.push(n);
      groups.set(n.object_type, arr);
    }
    const groupOrder = Array.from(groups.keys()).sort();
    let idx = 0;
    for (const gKey of groupOrder) {
      const groupNodes = (groups.get(gKey) ?? []).slice().sort((a, b) => a.id.localeCompare(b.id));
      for (const node of groupNodes) {
        const angle = (idx / count) * Math.PI * 2;
        const radius =
          node.object_type === "Chokepoint"
            ? 2.2
            : node.object_type === "MarketInstrument"
              ? 6.0
              : 4.1 + (idx % 3) * 0.55;
        const dx = deltaX[node.id] ?? 0;
        const isSelected = node.id === selectedNodeId;
        graph.addNode(node.id, {
          label: node.id,
          x: Math.cos(angle) * radius,
          y: Math.sin(angle) * radius,
          size: Math.min(18, 6 + node.degree * 0.8 + Math.abs(dx) * 8 + (isSelected ? 3 : 0)),
          color: isSelected ? "#ffffff" : shockColor(dx, node.object_type),
        });
        idx += 1;
      }
    }

    for (const edge of graphData.edges) {
      if (!graph.hasNode(edge.source) || !graph.hasNode(edge.target)) continue;
      graph.addDirectedEdgeWithKey(edge.id, edge.source, edge.target, {
        size: Math.max(0.8, Math.min(3.5, Math.abs(edge.weight) * 3.0)),
        color: CHANNEL_COLORS[edge.channel] ?? "#5f6b7d",
        label: edge.channel,
      });
    }

    const renderer = new Sigma(graph, container, {
      settings: {
        renderLabels: true,
        minCameraRatio: 0.25,
        maxCameraRatio: 4,
      },
      styles: {
        ...DEFAULT_STYLES,
        nodes: {
          ...DEFAULT_STYLES.nodes,
          labelColor: "#cfd6e0",
          labelSize: 10,
          labelFont: "JetBrains Mono, monospace",
          backdropColor: "#10141c",
        },
        edges: {
          ...DEFAULT_STYLES.edges,
          labelColor: "#8a94a6",
          labelSize: 9,
          labelFont: "JetBrains Mono, monospace",
        },
      },
    });

    renderer.on("clickNode", ({ node }) => {
      onNodeClickRef.current?.(node);
    });

    sigmaRef.current = renderer;
    return () => {
      renderer.kill();
      sigmaRef.current = null;
    };
  }, [graphData, deltaX, selectedNodeId]);

  const summary = graphData?.spectral_summary;

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        width: "100%",
        background: "#090c10",
        border: "1px solid var(--border-default)",
        borderRadius: 6,
        overflow: "hidden",
      }}
    >
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 6,
          padding: "6px 10px",
          borderBottom: "1px solid var(--border-subtle)",
          background: "rgba(12,15,20,0.85)",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <span
            className="mono"
            style={{ fontSize: 10, letterSpacing: "0.06em", color: "var(--text-primary)" }}
          >
            CAUSAL GRAPH · SIGMA
          </span>
          {summary && (
            <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
              {summary.node_count}N · {summary.edge_count}E · NNZ {summary.csr_nnz_total}
            </span>
          )}
        </div>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 3 }}>
          {CHANNEL_FILTERS.map((ch) => {
            const active = channelFilter === ch;
            return (
              <button
                key={ch}
                type="button"
                onClick={() => onChannelChange(ch)}
                className="mono"
                style={{
                  fontSize: 9,
                  padding: "2px 6px",
                  borderRadius: 3,
                  border: `1px solid ${active ? "rgba(255,255,255,0.28)" : "var(--border-subtle)"}`,
                  background: active ? "var(--bg-active)" : "transparent",
                  color: active ? "var(--text-primary)" : "var(--text-muted)",
                }}
              >
                {ch === "ALL" ? "ALL" : ch.replace("_", " ")}
              </button>
            );
          })}
        </div>
      </div>

      <div style={{ position: "relative", flex: 1, minHeight: 220 }}>
        <div ref={containerRef} style={{ position: "absolute", inset: 0 }} />
        <div
          className="mono"
          style={{
            position: "absolute",
            bottom: 6,
            left: 8,
            fontSize: 9.5,
            color: "var(--text-muted)",
            pointerEvents: "none",
          }}
        >
          Click any node to trigger counterfactual Leontief What-If shock
        </div>
      </div>
    </div>
  );
}
