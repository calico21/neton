"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Play, RotateCcw } from "lucide-react";
import type Graph from "graphology";
import type Sigma from "sigma";
import type { Attributes } from "graphology-types";
import type { EdgeDisplayData, NodeDisplayData } from "sigma/types";
import { formatUtcShort } from "@/lib/data_client";
import type { WhatIfResult } from "@/lib/whatif_math";
import type {
  EdgeChannel,
  GraphCausalPayload,
  GraphNode,
  OverpassEvent,
  PassesPayload,
  RoiDefinition,
} from "@/lib/types";

export interface CausalGraphPanelProps {
  graph: GraphCausalPayload;
  passes: PassesPayload | null;
  rois: RoiDefinition[];
  whatIfResult: WhatIfResult | null;
  onRunWhatIf: (nodeId: string, magnitude: number) => void;
  onClearWhatIf: () => void;
  onSelectRoi: (roiId: string) => void;
}

const EDGE_CHANNEL_COLOR: Record<EdgeChannel, string> = {
  supply_volume: "#6C9BC2",
  input_cost: "#B89352",
  freight_rate: "#B57A57",
  regulatory_access: "#B85D56",
  revenue_demand: "#6B9E78",
  substitutability: "#6A7380",
  epistemic: "#8E8AA8",
};

const EDGE_CHANNEL_LABELS: Array<{ key: EdgeChannel; label: string }> = [
  { key: "supply_volume", label: "Supply volume" },
  { key: "input_cost", label: "Input cost" },
  { key: "freight_rate", label: "Freight rate" },
  { key: "regulatory_access", label: "Regulatory" },
  { key: "revenue_demand", label: "Demand" },
  { key: "substitutability", label: "Substitutability" },
  { key: "epistemic", label: "Epistemic" },
];

const QUICK_PRESETS: Array<{ label: string; nodeId: string; magnitude: number }> = [
  { label: "Hormuz −50%", nodeId: "CHOKE_HORMUZ", magnitude: -0.5 },
  { label: "Suez −40%", nodeId: "CHOKE_SUEZ", magnitude: -0.4 },
  { label: "TSM −35%", nodeId: "TSM", magnitude: -0.35 },
  { label: "Taiwan Strait −60%", nodeId: "CHOKE_TAIWAN_STRAIT", magnitude: -0.6 },
];

type RingTier = "inner" | "middle" | "outer";

function classifyRing(node: GraphNode): RingTier {
  const idUpper = node.node_id.toUpperCase();
  const typeLower = node.node_type.toLowerCase();
  const clusterLower = node.cluster.toLowerCase();
  if (
    idUpper.startsWith("CHOKE_") ||
    typeLower.includes("chokepoint") ||
    clusterLower.includes("chokepoint")
  ) {
    return "inner";
  }
  if (
    node.roi_id !== null ||
    typeLower.includes("roi") ||
    typeLower.includes("fab") ||
    typeLower.includes("refinery") ||
    typeLower.includes("port") ||
    typeLower.includes("orbital")
  ) {
    return "middle";
  }
  return "outer";
}

function baseNodeColor(ring: RingTier): string {
  if (ring === "inner") return "#B89352";
  if (ring === "middle") return "#6C9BC2";
  return "#6A7380";
}

function baseNodeSize(ring: RingTier): number {
  if (ring === "inner") return 10;
  if (ring === "middle") return 7.5;
  return 5.5;
}

interface PositionedNode {
  node: GraphNode;
  ring: RingTier;
  x: number;
  y: number;
}

function computeDeterministicLayout(nodes: GraphNode[]): PositionedNode[] {
  const tiers: Record<RingTier, GraphNode[]> = { inner: [], middle: [], outer: [] };
  for (const node of nodes) tiers[classifyRing(node)].push(node);

  const sortFn = (a: GraphNode, b: GraphNode) =>
    a.cluster.localeCompare(b.cluster) || a.node_id.localeCompare(b.node_id);
  tiers.inner.sort(sortFn);
  tiers.middle.sort(sortFn);
  tiers.outer.sort(sortFn);

  const radii: Record<RingTier, number> = { inner: 1.0, middle: 2.35, outer: 3.85 };
  const angleOffset: Record<RingTier, number> = {
    inner: -Math.PI / 2,
    middle: -Math.PI / 2 + 0.22,
    outer: -Math.PI / 2 + 0.11,
  };

  const placed: PositionedNode[] = [];
  (["inner", "middle", "outer"] as RingTier[]).forEach((ring) => {
    const list = tiers[ring];
    const r = radii[ring];
    const count = list.length;
    if (count === 0) return;
    list.forEach((node, idx) => {
      const radius = count === 1 && ring === "inner" ? 0 : r;
      const theta = angleOffset[ring] + (idx / count) * Math.PI * 2;
      placed.push({
        node,
        ring,
        x: Number((Math.cos(theta) * radius).toFixed(5)),
        y: Number((Math.sin(theta) * radius).toFixed(5)),
      });
    });
  });

  return placed;
}

export function CausalGraphPanel({
  graph,
  passes,
  rois,
  whatIfResult,
  onRunWhatIf,
  onClearWhatIf,
  onSelectRoi,
}: CausalGraphPanelProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const sigmaRef = useRef<Sigma | null>(null);
  const graphRef = useRef<Graph | null>(null);

  const nodeIdSet = useMemo(() => new Set(graph.nodes.map((n) => n.node_id)), [graph.nodes]);

  const [selectedNodeId, setSelectedNodeId] = useState<string>(() => {
    const preset = QUICK_PRESETS.find((p) => graph.nodes.some((n) => n.node_id === p.nodeId));
    return preset?.nodeId ?? graph.nodes[0]?.node_id ?? "";
  });
  const [magnitude, setMagnitude] = useState<number>(-0.5);
  const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null);
  const [renderError, setRenderError] = useState<string | null>(null);

  const whatIfRef = useRef<WhatIfResult | null>(whatIfResult);
  const selectedRef = useRef<string>(selectedNodeId);
  const hoveredRef = useRef<string | null>(hoveredNodeId);

  whatIfRef.current = whatIfResult;
  selectedRef.current = selectedNodeId;
  hoveredRef.current = hoveredNodeId;

  useEffect(() => {
    if (selectedNodeId && !nodeIdSet.has(selectedNodeId)) {
      setSelectedNodeId(graph.nodes[0]?.node_id ?? "");
    }
  }, [graph.nodes, nodeIdSet, selectedNodeId]);

  const groupedNodes = useMemo(() => {
    const inner: GraphNode[] = [];
    const middle: GraphNode[] = [];
    const outer: GraphNode[] = [];
    for (const n of graph.nodes) {
      const r = classifyRing(n);
      if (r === "inner") inner.push(n);
      else if (r === "middle") middle.push(n);
      else outer.push(n);
    }
    const cmp = (a: GraphNode, b: GraphNode) => a.node_id.localeCompare(b.node_id);
    inner.sort(cmp);
    middle.sort(cmp);
    outer.sort(cmp);
    return { inner, middle, outer };
  }, [graph.nodes]);

  const positioned = useMemo(() => computeDeterministicLayout(graph.nodes), [graph.nodes]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;

    let cancelled = false;
    setRenderError(null);

    const mount = async () => {
      try {
        const [{ default: GraphCtor }, { default: SigmaCtor }] = await Promise.all([
          import("graphology"),
          import("sigma"),
        ]);
        if (cancelled || !containerRef.current) return;

        const g = new GraphCtor({ multi: true, type: "directed" });
        for (const p of positioned) {
          g.addNode(p.node.node_id, {
            label: p.node.node_id,
            fullLabel: `${p.node.label} (${p.node.node_id})`,
            x: p.x,
            y: p.y,
            size: baseNodeSize(p.ring),
            color: baseNodeColor(p.ring),
            ring: p.ring,
            roiId: p.node.roi_id,
          });
        }

        const seenEdgeKeys = new Set<string>();
        for (const e of graph.edges) {
          if (!g.hasNode(e.src) || !g.hasNode(e.dst)) continue;
          const key = seenEdgeKeys.has(e.edge_id) ? `${e.edge_id}_${seenEdgeKeys.size}` : e.edge_id;
          seenEdgeKeys.add(key);
          g.addDirectedEdgeWithKey(key, e.src, e.dst, {
            size: Math.max(0.8, Math.min(2.6, 0.7 + Math.abs(e.signed_weight) * 1.8)),
            color: EDGE_CHANNEL_COLOR[e.channel] ?? "#6A7380",
            channel: e.channel,
            signedWeight: e.signed_weight,
          });
        }

        const sigmaInstance = new SigmaCtor(g, containerRef.current, {
          allowInvalidContainer: true,
          renderLabels: true,
          renderEdgeLabels: false,
          defaultNodeColor: "#6C9BC2",
          defaultEdgeColor: "#2B313B",
          defaultEdgeType: "arrow",
          labelFont: "IBM Plex Mono, ui-monospace, monospace",
          labelSize: 9,
          labelWeight: "400",
          labelDensity: 0.7,
          labelRenderedSizeThreshold: 7.5,
          labelColor: { color: "#A2ABB6" },
          minCameraRatio: 0.25,
          maxCameraRatio: 2.2,
          zIndex: true,
          nodeReducer: (node: string, data: Attributes): Partial<NodeDisplayData> => {
            const wi = whatIfRef.current;
            const hov = hoveredRef.current;
            const sel = selectedRef.current;
            const baseSize = typeof data.size === "number" ? data.size : 6.5;
            const baseColor = typeof data.color === "string" ? data.color : "#6C9BC2";

            if (wi) {
              const delta = wi.deltaByNode[node];
              if (node === wi.shockNodeId) {
                return { ...data, color: "#B85D56", size: 14, zIndex: 10, highlighted: true };
              }
              if (delta !== undefined && Math.abs(delta) > 1e-4) {
                const mag = Math.min(1, Math.abs(delta) / Math.max(0.05, Math.abs(wi.shockMagnitude)));
                return {
                  ...data,
                  color: delta < 0 ? "#B89352" : "#6B9E78",
                  size: 6.5 + mag * 6.5,
                  zIndex: 5,
                };
              }
              return {
                ...data,
                color: "#22272F",
                size: Math.max(3.5, baseSize * 0.7),
                label: hov === node || sel === node ? String(data.label ?? node) : "",
                zIndex: 0,
              };
            }

            if (hov) {
              const connected = node === hov || g.areNeighbors(node, hov);
              if (!connected) return { ...data, color: "#22272F", label: "", zIndex: 0 };
              return {
                ...data,
                color: node === hov ? "#E6E9ED" : baseColor,
                size: node === hov ? baseSize + 2.5 : baseSize + 1,
                zIndex: 5,
              };
            }

            if (node === sel) {
              return { ...data, size: baseSize + 2.5, highlighted: true, zIndex: 6 };
            }

            return data;
          },
          edgeReducer: (edge: string, data: Attributes): Partial<EdgeDisplayData> => {
            const wi = whatIfRef.current;
            const hov = hoveredRef.current;
            const src = g.source(edge);
            const dst = g.target(edge);
            const baseColor = typeof data.color === "string" ? data.color : "#2B313B";
            const baseSize = typeof data.size === "number" ? data.size : 1.0;

            if (wi) {
              const srcImpacted = wi.deltaByNode[src] !== undefined || src === wi.shockNodeId;
              const dstImpacted = wi.deltaByNode[dst] !== undefined || dst === wi.shockNodeId;
              if (srcImpacted && dstImpacted) {
                return { ...data, color: baseColor, size: baseSize + 0.8, zIndex: 4 };
              }
              return { ...data, color: "#171B21", size: 0.5, zIndex: 0 };
            }

            if (hov) {
              if (src === hov || dst === hov) {
                return { ...data, color: baseColor, size: baseSize + 0.8, zIndex: 4 };
              }
              return { ...data, color: "#171B21", size: 0.5, zIndex: 0 };
            }

            return data;
          },
        });

        sigmaInstance.on("clickNode", ({ node }) => setSelectedNodeId(node));
        sigmaInstance.on("enterNode", ({ node }) => setHoveredNodeId(node));
        sigmaInstance.on("leaveNode", () => setHoveredNodeId(null));

        graphRef.current = g;
        sigmaRef.current = sigmaInstance;
      } catch (err) {
        if (!cancelled) {
          setRenderError(err instanceof Error ? err.message : "Failed to initialize WebGL graph.");
        }
      }
    };

    void mount();

    return () => {
      cancelled = true;
      if (sigmaRef.current) {
        sigmaRef.current.kill();
        sigmaRef.current = null;
      }
      graphRef.current = null;
    };
  }, [graph.edges, positioned]);

  useEffect(() => {
    sigmaRef.current?.refresh();
  }, [whatIfResult, selectedNodeId, hoveredNodeId]);

  const confirmingOverpasses = useMemo(() => {
    if (!whatIfResult || !passes) return [];
    const roiIds = new Set<string>();
    const nodeToRoiIds = new Map<string, string[]>();
    for (const roi of rois) {
      for (const nid of roi.linked_node_ids) {
        const list = nodeToRoiIds.get(nid) ?? [];
        list.push(roi.roi_id);
        nodeToRoiIds.set(nid, list);
      }
    }
    for (const item of whatIfResult.topImpacted) {
      if (item.roiId) roiIds.add(item.roiId);
      const linked = nodeToRoiIds.get(item.nodeId);
      if (linked) for (const rid of linked) roiIds.add(rid);
    }

    const found: OverpassEvent[] = [];
    for (const rid of roiIds) {
      const next = passes.next_pass_by_roi[rid];
      if (next) found.push(next);
    }
    if (found.length === 0) {
      for (const p of passes.passes) {
        if (roiIds.has(p.roi_id)) found.push(p);
      }
    }
    const dedup = new Map<string, OverpassEvent>();
    for (const p of found) {
      if (!dedup.has(p.roi_id)) dedup.set(p.roi_id, p);
    }
    return Array.from(dedup.values())
      .sort((a, b) => new Date(a.aos_utc).getTime() - new Date(b.aos_utc).getTime())
      .slice(0, 6);
  }, [whatIfResult, passes, rois]);

  const roiNameById = useMemo(() => {
    const m = new Map<string, string>();
    for (const r of rois) m.set(r.roi_id, r.name);
    return m;
  }, [rois]);

  const spectralOk = graph.rho_w_eff <= graph.rho_cap;
  const maxImpactAbs = whatIfResult
    ? Math.max(...whatIfResult.topImpacted.map((x) => Math.abs(x.deltaX)), 0.01)
    : 1;

  return (
    <div className="flex h-full w-full flex-col bg-canvas text-ink lg:flex-row">
      {/* Main Sigma Canvas */}
      <div className="relative flex min-h-[380px] flex-1 flex-col border-b border-rule lg:border-b-0 lg:border-r">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-rule bg-surface px-4 py-2">
          <div className="flex items-baseline gap-2.5">
            <h1 className="text-[13px] font-medium text-ink">Causal supply-chain graph</h1>
            <span className="font-mono text-[10px] tabular-nums text-inkDim">
              {graph.n_nodes} nodes · {graph.n_edges} edges
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-4 font-mono text-[10px] tabular-nums">
            <span className={spectralOk ? "text-ok" : "text-crit"}>
              ρ(γ W_eff) {graph.rho_w_eff.toFixed(3)} ≤ {graph.rho_cap.toFixed(2)}
            </span>
            <span className="text-inkMuted">γ {graph.gamma_damping.toFixed(2)}</span>
            <span className="text-inkDim" title={graph.source_leontief_sha256}>
              {graph.source_leontief_sha256.slice(0, 10)}
            </span>
          </div>
        </div>

        <div className="relative flex-1 bg-canvas">
          <div ref={containerRef} className="h-full w-full" />
          {renderError && (
            <div className="absolute inset-0 flex items-center justify-center bg-canvas p-6 text-center font-mono text-xs text-crit">
              WebGL graph error: {renderError}
            </div>
          )}
        </div>

        {/* Minimal flat legend bar docked cleanly below canvas */}
        <div className="flex shrink-0 flex-wrap items-center justify-between gap-x-4 gap-y-1 border-t border-rule bg-surface px-4 py-1.5 text-[10px] text-inkMuted">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <span className="flex items-center gap-1.5">
                <span className="h-[5px] w-[5px] rounded-full bg-warn" />
                Chokepoints
              </span>
              <span className="flex items-center gap-1.5">
                <span className="h-[5px] w-[5px] rounded-full bg-accent" />
                Orbital ROIs
              </span>
              <span className="flex items-center gap-1.5">
                <span className="h-[5px] w-[5px] rounded-full bg-[#6A7380]" />
                Equities / ETFs
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-inkDim">
              {EDGE_CHANNEL_LABELS.map((item) => (
                <span key={item.key} className="flex items-center gap-1">
                  <span
                    className="h-[2px] w-2.5"
                    style={{ backgroundColor: EDGE_CHANNEL_COLOR[item.key] }}
                  />
                  {item.label}
                </span>
              ))}
            </div>
        </div>
      </div>

      {/* Right What-If Control Dossier */}
      <aside className="flex w-full shrink-0 flex-col bg-surface lg:w-[360px]">
        <div className="flex items-start justify-between border-b border-rule px-5 py-3.5">
          <div>
            <h2 className="text-[14px] font-medium text-ink">What-if propagation</h2>
            <p className="mt-0.5 text-[11px] text-inkDim">
              Damped Neumann series Σ(γ W_eff)ᵏ s₀
            </p>
          </div>
          {whatIfResult && (
            <button
              type="button"
              onClick={onClearWhatIf}
              className="inline-flex items-center gap-1 font-mono text-[10px] text-inkMuted hover:text-ink"
            >
              <RotateCcw className="h-3 w-3" strokeWidth={1.5} />
              Clear
            </button>
          )}
        </div>

        <div className="flex-1 overflow-y-auto">
          {/* Quick Presets */}
          <div className="border-b border-rule px-5 py-3.5">
            <div className="mb-2 text-[11px] font-medium text-inkMuted">Presets</div>
            <div className="grid grid-cols-2 gap-1.5">
              {QUICK_PRESETS.map((preset) => {
                const exists = nodeIdSet.has(preset.nodeId);
                return (
                  <button
                    key={preset.label}
                    type="button"
                    disabled={!exists}
                    onClick={() => {
                      setSelectedNodeId(preset.nodeId);
                      setMagnitude(preset.magnitude);
                      onRunWhatIf(preset.nodeId, preset.magnitude);
                    }}
                    className={`rounded-[2px] border px-2 py-1.5 text-left font-mono text-[11px] tabular-nums transition-colors ${
                      exists
                        ? "border-rule bg-elevated text-ink hover:border-inkDim"
                        : "cursor-not-allowed border-ruleSubtle text-inkDim/50"
                    }`}
                  >
                    {preset.label}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Node Picker & Slider */}
          <div className="space-y-3 border-b border-rule px-5 py-4">
            <div>
              <label
                htmlFor="whatif-node-select"
                className="mb-1.5 block text-[11px] text-inkMuted"
              >
                Shock origin node
              </label>
              <select
                id="whatif-node-select"
                value={selectedNodeId}
                onChange={(e) => setSelectedNodeId(e.target.value)}
                className="w-full rounded-[2px] border border-rule bg-canvas px-2.5 py-1.5 font-mono text-[11px] text-ink outline-none focus:border-accent"
              >
                {groupedNodes.inner.length > 0 && (
                  <optgroup label="Chokepoints">
                    {groupedNodes.inner.map((n) => (
                      <option key={n.node_id} value={n.node_id}>
                        {n.node_id} — {n.label}
                      </option>
                    ))}
                  </optgroup>
                )}
                {groupedNodes.middle.length > 0 && (
                  <optgroup label="Orbital ROIs">
                    {groupedNodes.middle.map((n) => (
                      <option key={n.node_id} value={n.node_id}>
                        {n.node_id} — {n.label}
                      </option>
                    ))}
                  </optgroup>
                )}
                {groupedNodes.outer.length > 0 && (
                  <optgroup label="Bottlenecks / Equities / ETFs">
                    {groupedNodes.outer.map((n) => (
                      <option key={n.node_id} value={n.node_id}>
                        {n.node_id} — {n.label}
                      </option>
                    ))}
                  </optgroup>
                )}
              </select>
            </div>

            <div>
              <div className="mb-1.5 flex items-baseline justify-between text-[11px]">
                <span className="text-inkMuted">Magnitude s₀</span>
                <span
                  className={`font-mono tabular-nums ${
                    magnitude < 0 ? "text-crit" : magnitude > 0 ? "text-ok" : "text-inkMuted"
                  }`}
                >
                  {magnitude >= 0 ? "+" : ""}
                  {magnitude.toFixed(2)} ({Math.round(magnitude * 100)}%)
                </span>
              </div>
              <input
                type="range"
                min={-1}
                max={1}
                step={0.05}
                value={magnitude}
                onChange={(e) => setMagnitude(Number(e.target.value))}
                className="neton-slider h-1 w-full cursor-pointer bg-rule"
              />
            </div>

            <button
              type="button"
              disabled={!selectedNodeId}
              onClick={() => onRunWhatIf(selectedNodeId, magnitude)}
              className="flex w-full items-center justify-center gap-1.5 rounded-[2px] border border-accent bg-accent/15 px-3 py-1.5 text-[12px] font-medium text-ink transition-colors hover:bg-accent/25 disabled:opacity-40"
            >
              <Play className="h-3.5 w-3.5" strokeWidth={1.5} />
              <span>Run simulation</span>
            </button>
          </div>

          {/* Results */}
          {!whatIfResult ? (
            <p className="px-5 py-6 text-[12px] text-inkDim">
              Select an origin node and magnitude to propagate damped shock Δx across the supply graph.
            </p>
          ) : (
            <>
              <div className="flex items-center justify-between border-b border-rule px-5 py-3 font-mono text-[11px] tabular-nums">
                <span>
                  <span className="text-inkDim">Total |Δx| </span>
                  <span className="text-warn">{whatIfResult.totalAbsPropagation.toFixed(3)}</span>
                </span>
                <span className="text-inkMuted">
                  {whatIfResult.shockNodeId} · γ {whatIfResult.gammaUsed.toFixed(2)}
                </span>
              </div>

              <div className="border-b border-rule px-5 py-4">
                <div className="mb-2 flex items-baseline justify-between">
                  <h3 className="text-[12px] font-medium text-ink">Impacted nodes</h3>
                  <span className="font-mono text-[10px] tabular-nums text-inkDim">
                    {whatIfResult.topImpacted.length}
                  </span>
                </div>
                <div className="divide-y divide-ruleSubtle">
                  {whatIfResult.topImpacted.map((item) => {
                    const widthPct = Math.max(
                      3,
                      Math.min(100, (Math.abs(item.deltaX) / maxImpactAbs) * 100),
                    );
                    const isNeg = item.deltaX < 0;
                    return (
                      <button
                        key={item.nodeId}
                        type="button"
                        onClick={() => {
                          if (item.roiId) onSelectRoi(item.roiId);
                        }}
                        className={`block w-full py-2 text-left transition-colors ${
                          item.roiId ? "cursor-pointer hover:bg-elevated/60" : "cursor-default"
                        }`}
                      >
                        <div className="flex items-baseline justify-between gap-2 font-mono text-[11px]">
                          <span className="truncate text-ink">
                            {item.nodeId}
                            {item.roiId && <span className="ml-1.5 text-[10px] text-accent">ROI</span>}
                          </span>
                          <span className={`shrink-0 tabular-nums ${isNeg ? "text-crit" : "text-ok"}`}>
                            {item.deltaX >= 0 ? "+" : ""}
                            {item.deltaX.toFixed(4)}
                          </span>
                        </div>
                        <div className="mt-1.5 h-[2px] w-full bg-elevated">
                          <div
                            className={`h-full ${isNeg ? "bg-crit" : "bg-ok"}`}
                            style={{ width: `${widthPct}%` }}
                          />
                        </div>
                        <div className="mt-1 truncate text-[10px] text-inkDim">
                          {item.label} · {item.nodeType}
                        </div>
                      </button>
                    );
                  })}
                </div>
              </div>

              <div className="px-5 py-4">
                <h3 className="mb-2 text-[12px] font-medium text-ink">
                  Confirming overpasses
                </h3>
                {confirmingOverpasses.length === 0 ? (
                  <p className="text-[12px] text-inkDim">
                    No scheduled overpasses matched impacted ROIs.
                  </p>
                ) : (
                  <div className="divide-y divide-ruleSubtle">
                    {confirmingOverpasses.map((p) => (
                      <button
                        key={p.pass_id}
                        type="button"
                        onClick={() => onSelectRoi(p.roi_id)}
                        className="block w-full py-2 text-left transition-colors hover:bg-elevated/60"
                      >
                        <div className="flex items-baseline justify-between gap-2 text-[12px]">
                          <span className="truncate font-medium text-ink">
                            {roiNameById.get(p.roi_id) ?? p.roi_id}
                          </span>
                          <span
                            className={`shrink-0 font-mono text-[10px] ${
                              p.recommended_modality === "FORCE_SAR_S5P"
                                ? "text-warn"
                                : p.recommended_modality === "OPTICAL_OK"
                                  ? "text-ok"
                                  : "text-inkDim"
                            }`}
                          >
                            {p.recommended_modality === "FORCE_SAR_S5P" ? "SAR" : "Optical"}
                          </span>
                        </div>
                        <div className="mt-0.5 flex items-center justify-between font-mono text-[10px] tabular-nums text-inkDim">
                          <span>{p.satellite_name}</span>
                          <span>
                            {formatUtcShort(p.tca_utc).slice(5, 16)} ·{" "}
                            {p.cloud_cover_forecast_pct !== null
                              ? `${Math.round(p.cloud_cover_forecast_pct)}% cloud`
                              : "n/a"}
                          </span>
                        </div>
                      </button>
                    ))}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </aside>
    </div>
  );
}
