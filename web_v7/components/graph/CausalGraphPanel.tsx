"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import {
  GitBranch,
  Orbit,
  Play,
  RotateCcw,
  ShieldCheck,
  Zap,
} from "lucide-react";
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
  supply_volume: "#38BDF8",
  input_cost: "#F59E0B",
  freight_rate: "#F97316",
  regulatory_access: "#EF4444",
  revenue_demand: "#10B981",
  substitutability: "#64748B",
  epistemic: "#A855F7",
};

const EDGE_CHANNEL_LABELS: Array<{ key: EdgeChannel; label: string }> = [
  { key: "supply_volume", label: "supply_volume" },
  { key: "input_cost", label: "input_cost" },
  { key: "freight_rate", label: "freight_rate" },
  { key: "regulatory_access", label: "regulatory_access" },
  { key: "revenue_demand", label: "revenue_demand" },
  { key: "substitutability", label: "substitutability" },
  { key: "epistemic", label: "epistemic" },
];

const QUICK_PRESETS: Array<{ label: string; nodeId: string; magnitude: number }> = [
  { label: "CHOKE_HORMUZ -50%", nodeId: "CHOKE_HORMUZ", magnitude: -0.5 },
  { label: "CHOKE_SUEZ -40%", nodeId: "CHOKE_SUEZ", magnitude: -0.4 },
  { label: "TSM -35%", nodeId: "TSM", magnitude: -0.35 },
  { label: "CHOKE_TAIWAN_STRAIT -60%", nodeId: "CHOKE_TAIWAN_STRAIT", magnitude: -0.6 },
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
  if (ring === "inner") return "#F59E0B";
  if (ring === "middle") return "#38BDF8";
  return "#64748B";
}

function baseNodeSize(ring: RingTier): number {
  if (ring === "inner") return 11;
  if (ring === "middle") return 8.5;
  return 6.5;
}

interface PositionedNode {
  node: GraphNode;
  ring: RingTier;
  x: number;
  y: number;
}

function computeDeterministicLayout(nodes: GraphNode[]): PositionedNode[] {
  const tiers: Record<RingTier, GraphNode[]> = {
    inner: [],
    middle: [],
    outer: [],
  };
  for (const node of nodes) {
    tiers[classifyRing(node)].push(node);
  }

  const sortFn = (a: GraphNode, b: GraphNode) =>
    a.cluster.localeCompare(b.cluster) || a.node_id.localeCompare(b.node_id);

  tiers.inner.sort(sortFn);
  tiers.middle.sort(sortFn);
  tiers.outer.sort(sortFn);

  const radii: Record<RingTier, number> = {
    inner: 1.0,
    middle: 2.35,
    outer: 3.85,
  };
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

  // Build and mount Sigma dynamically (SSR-safe)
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
            label: `${p.node.label} (${p.node.node_id})`,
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
            size: Math.max(1.0, Math.min(3.5, 0.8 + Math.abs(e.signed_weight) * 2.2)),
            color: EDGE_CHANNEL_COLOR[e.channel] ?? "#64748B",
            channel: e.channel,
            signedWeight: e.signed_weight,
          });
        }

        const sigmaInstance = new SigmaCtor(g, containerRef.current, {
          allowInvalidContainer: true,
          renderLabels: true,
          renderEdgeLabels: false,
          defaultNodeColor: "#38BDF8",
          defaultEdgeColor: "#334155",
          defaultEdgeType: "arrow",
          labelFont: "ui-monospace, SFMono-Regular, Menlo, monospace",
          labelSize: 10,
          labelWeight: "500",
          labelColor: { color: "#CBD5E1" },
          minCameraRatio: 0.25,
          maxCameraRatio: 2.2,
          zIndex: true,
          nodeReducer: (node: string, data: Attributes): Partial<NodeDisplayData> => {
            const wi = whatIfRef.current;
            const hov = hoveredRef.current;
            const sel = selectedRef.current;
            const baseSize = typeof data.size === "number" ? data.size : 7;
            const baseColor = typeof data.color === "string" ? data.color : "#38BDF8";

            if (wi) {
              const delta = wi.deltaByNode[node];
              if (node === wi.shockNodeId) {
                return {
                  ...data,
                  color: "#EF4444",
                  size: 16,
                  zIndex: 10,
                  highlighted: true,
                };
              }
              if (delta !== undefined && Math.abs(delta) > 1e-4) {
                const mag = Math.min(1, Math.abs(delta) / Math.max(0.05, Math.abs(wi.shockMagnitude)));
                return {
                  ...data,
                  color: delta < 0 ? "#F59E0B" : "#10B981",
                  size: 7.5 + mag * 7.5,
                  zIndex: 5,
                };
              }
              return {
                ...data,
                color: "#1E293B",
                size: Math.max(4, baseSize * 0.72),
                label: hov === node || sel === node ? String(data.label ?? node) : "",
                zIndex: 0,
              };
            }

            if (hov) {
              const connected = node === hov || g.areNeighbors(node, hov);
              if (!connected) {
                return {
                  ...data,
                  color: "#1E293B",
                  label: "",
                  zIndex: 0,
                };
              }
              return {
                ...data,
                color: node === hov ? "#FFFFFF" : baseColor,
                size: node === hov ? baseSize + 3 : baseSize + 1,
                zIndex: 5,
              };
            }

            if (node === sel) {
              return {
                ...data,
                size: baseSize + 3,
                highlighted: true,
                zIndex: 6,
              };
            }

            return data;
          },
          edgeReducer: (edge: string, data: Attributes): Partial<EdgeDisplayData> => {
            const wi = whatIfRef.current;
            const hov = hoveredRef.current;
            const src = g.source(edge);
            const dst = g.target(edge);
            const baseColor = typeof data.color === "string" ? data.color : "#334155";
            const baseSize = typeof data.size === "number" ? data.size : 1.2;

            if (wi) {
              const srcImpacted = wi.deltaByNode[src] !== undefined || src === wi.shockNodeId;
              const dstImpacted = wi.deltaByNode[dst] !== undefined || dst === wi.shockNodeId;
              if (srcImpacted && dstImpacted) {
                return {
                  ...data,
                  color: baseColor,
                  size: baseSize + 1.0,
                  zIndex: 4,
                };
              }
              return {
                ...data,
                color: "#161E29",
                size: 0.6,
                zIndex: 0,
              };
            }

            if (hov) {
              if (src === hov || dst === hov) {
                return {
                  ...data,
                  color: baseColor,
                  size: baseSize + 0.9,
                  zIndex: 4,
                };
              }
              return {
                ...data,
                color: "#161E29",
                size: 0.6,
                zIndex: 0,
              };
            }

            return data;
          },
        });

        sigmaInstance.on("clickNode", ({ node }) => {
          setSelectedNodeId(node);
        });
        sigmaInstance.on("enterNode", ({ node }) => {
          setHoveredNodeId(node);
        });
        sigmaInstance.on("leaveNode", () => {
          setHoveredNodeId(null);
        });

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

  // Refresh Sigma display smoothly on interaction or What-If change
  useEffect(() => {
    sigmaRef.current?.refresh();
  }, [whatIfResult, selectedNodeId, hoveredNodeId]);

  // Confirming/refuting next satellite overpasses for impacted ROIs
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
      if (linked) {
        for (const rid of linked) roiIds.add(rid);
      }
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
    <div className="flex h-full w-full flex-col bg-obsidian text-[#E5EDF5] lg:flex-row">
      {/* Left/Main Sigma Canvas */}
      <div className="relative flex min-h-[380px] flex-1 flex-col border-b border-hairline lg:border-b-0 lg:border-r">
        {/* Top Provenance & Spectral Radius Bar */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-hairline bg-panel px-4 py-2">
          <div className="flex items-center gap-2">
            <GitBranch className="h-4 w-4 text-signalCyan" />
            <span className="font-mono text-xs font-semibold uppercase tracking-wider text-white">
              Causal Supply-Chain Graph
            </span>
            <span className="rounded border border-hairline bg-obsidian px-1.5 py-0.5 font-mono text-[10px] text-textMuted">
              {graph.n_nodes}N · {graph.n_edges}E
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-2 font-mono text-[10px]">
            <span
              className={`flex items-center gap-1 rounded border px-2 py-0.5 ${
                spectralOk
                  ? "border-signalEmerald/40 bg-signalEmerald/10 text-signalEmerald"
                  : "border-signalCrimson/50 bg-signalCrimson/10 text-signalCrimson"
              }`}
              title="Damped Leontief spectral stability bound"
            >
              <ShieldCheck className="h-3 w-3" />
              ρ(γ W_eff) = {graph.rho_w_eff.toFixed(3)} ≤ {graph.rho_cap.toFixed(2)}
            </span>
            <span className="rounded border border-hairline bg-obsidian px-2 py-0.5 text-[#CBD5E1]">
              γ = {graph.gamma_damping.toFixed(2)}
            </span>
            <span
              className="rounded border border-hairline bg-obsidian px-2 py-0.5 text-textMuted"
              title={graph.source_leontief_sha256}
            >
              leontief:{graph.source_leontief_sha256.slice(0, 10)}…
            </span>
          </div>
        </div>

        {/* Sigma WebGL Container */}
        <div className="relative flex-1 bg-[#070A0E]">
          <div ref={containerRef} className="h-full w-full" />
          {renderError && (
            <div className="absolute inset-0 flex items-center justify-center bg-obsidian/90 p-6 text-center">
              <div className="max-w-md rounded border border-signalCrimson/50 bg-panel p-4 font-mono text-xs text-signalCrimson">
                WebGL graph initialization error: {renderError}
              </div>
            </div>
          )}

          {/* Ring Tier & Channel Legend Overlay */}
          <div className="pointer-events-none absolute bottom-3 left-3 flex max-w-[92%] flex-col gap-1.5 rounded border border-hairline bg-obsidian/90 px-2.5 py-2 font-mono text-[9px] backdrop-blur-sm">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[#CBD5E1]">
              <span className="flex items-center gap-1">
                <span className="h-2 w-2 rounded-full bg-signalAmber" />
                Inner: Chokepoints
              </span>
              <span className="flex items-center gap-1">
                <span className="h-2 w-2 rounded-full bg-signalCyan" />
                Middle: Orbital ROIs
              </span>
              <span className="flex items-center gap-1">
                <span className="h-2 w-2 rounded-full bg-[#64748B]" />
                Outer: Bottlenecks / Equities / ETFs
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 border-t border-hairline/70 pt-1 text-textMuted">
              {EDGE_CHANNEL_LABELS.map((item) => (
                <span key={item.key} className="flex items-center gap-1">
                  <span
                    className="h-1.5 w-3 rounded-sm"
                    style={{ backgroundColor: EDGE_CHANNEL_COLOR[item.key] }}
                  />
                  {item.label}
                </span>
              ))}
            </div>
          </div>
        </div>
      </div>

      {/* Right What-If Lab Control Panel */}
      <aside className="flex w-full shrink-0 flex-col bg-panel lg:w-[370px]">
        <div className="border-b border-hairline bg-obsidian/70 px-4 py-2.5">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-1.5 font-mono text-xs font-semibold uppercase tracking-wider text-white">
              <Zap className="h-3.5 w-3.5 text-signalAmber" />
              <span>What-If Propagation Lab</span>
            </div>
            {whatIfResult && (
              <button
                type="button"
                onClick={onClearWhatIf}
                className="flex items-center gap-1 rounded border border-hairline bg-panelAlt px-2 py-0.5 font-mono text-[10px] text-textMuted hover:border-signalCyan/50 hover:text-white"
              >
                <RotateCcw className="h-3 w-3" />
                Clear
              </button>
            )}
          </div>
          <p className="mt-1 text-[10px] text-textMuted">
            Copy-on-write Neumann series Σ(γ W_eff)ᵏ s₀ — zero mutation to base graph.
          </p>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto px-4 py-3">
          {/* Quick Presets */}
          <div>
            <div className="mb-1.5 font-mono text-[10px] uppercase tracking-wider text-textMuted">
              Quick Shock Presets
            </div>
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
                    title={exists ? `Run ${preset.label}` : `${preset.nodeId} not in loaded graph`}
                    className={`rounded border px-2 py-1.5 font-mono text-[10px] font-semibold transition ${
                      exists
                        ? "border-hairline bg-obsidian text-[#E5EDF5] hover:border-signalAmber/60 hover:text-signalAmber"
                        : "cursor-not-allowed border-hairline/50 bg-obsidian/40 text-textMuted/50"
                    }`}
                  >
                    {preset.label}
                  </button>
                );
              })}
            </div>
          </div>

          {/* Node Picker & Magnitude Slider */}
          <div className="space-y-2.5 rounded border border-hairline bg-obsidian/70 p-3">
            <div>
              <label
                htmlFor="whatif-node-select"
                className="mb-1 block font-mono text-[10px] uppercase tracking-wider text-textMuted"
              >
                Shock Origin Node
              </label>
              <select
                id="whatif-node-select"
                value={selectedNodeId}
                onChange={(e) => setSelectedNodeId(e.target.value)}
                className="w-full rounded border border-hairline bg-panel px-2 py-1.5 font-mono text-[11px] text-white outline-none focus:border-signalCyan"
              >
                {groupedNodes.inner.length > 0 && (
                  <optgroup label="Chokepoints (Inner Ring)">
                    {groupedNodes.inner.map((n) => (
                      <option key={n.node_id} value={n.node_id}>
                        {n.node_id} — {n.label}
                      </option>
                    ))}
                  </optgroup>
                )}
                {groupedNodes.middle.length > 0 && (
                  <optgroup label="Orbital ROIs (Middle Ring)">
                    {groupedNodes.middle.map((n) => (
                      <option key={n.node_id} value={n.node_id}>
                        {n.node_id} — {n.label}
                      </option>
                    ))}
                  </optgroup>
                )}
                {groupedNodes.outer.length > 0 && (
                  <optgroup label="Bottlenecks / Equities / ETFs (Outer Ring)">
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
              <div className="mb-1 flex items-center justify-between font-mono text-[10px]">
                <span className="uppercase tracking-wider text-textMuted">Shock Magnitude s₀</span>
                <span
                  className={`font-semibold ${
                    magnitude < 0
                      ? "text-signalCrimson"
                      : magnitude > 0
                        ? "text-signalEmerald"
                        : "text-textMuted"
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
                className="h-1.5 w-full cursor-pointer accent-signalCyan"
              />
              <div className="mt-0.5 flex justify-between font-mono text-[9px] text-textMuted">
                <span>-1.00</span>
                <span>0.00</span>
                <span>+1.00</span>
              </div>
            </div>

            <button
              type="button"
              disabled={!selectedNodeId}
              onClick={() => onRunWhatIf(selectedNodeId, magnitude)}
              className="flex w-full items-center justify-center gap-1.5 rounded border border-signalCyan/60 bg-signalCyan/15 px-3 py-1.5 font-mono text-[11px] font-semibold text-signalCyan transition hover:bg-signalCyan/25 disabled:opacity-40"
            >
              <Play className="h-3.5 w-3.5" />
              <span>Simulate Shock</span>
            </button>
          </div>

          {/* Ranked Impact Output */}
          {!whatIfResult ? (
            <div className="rounded border border-dashed border-hairline bg-obsidian/50 px-3 py-5 text-center font-mono text-[11px] text-textMuted">
              Select a node and magnitude or click a preset to propagate damped shock Δx.
            </div>
          ) : (
            <>
              <div className="grid grid-cols-2 gap-2 font-mono text-[10px]">
                <div className="rounded border border-hairline bg-obsidian/80 p-2">
                  <div className="text-[9px] uppercase text-textMuted">Total |Δx|</div>
                  <div className="mt-0.5 text-sm font-semibold text-signalAmber">
                    {whatIfResult.totalAbsPropagation.toFixed(3)}
                  </div>
                </div>
                <div className="rounded border border-hairline bg-obsidian/80 p-2">
                  <div className="text-[9px] uppercase text-textMuted">Seed / γ used</div>
                  <div className="mt-0.5 truncate text-[11px] font-semibold text-white">
                    {whatIfResult.shockNodeId} · {whatIfResult.gammaUsed.toFixed(2)}
                  </div>
                </div>
              </div>

              <div>
                <div className="mb-1.5 flex items-center justify-between font-mono text-[10px] uppercase tracking-wider text-[#CBD5E1]">
                  <span>Ranked Impacted Nodes (Δx)</span>
                  <span className="text-textMuted">{whatIfResult.topImpacted.length}</span>
                </div>
                <div className="space-y-1">
                  {whatIfResult.topImpacted.map((item) => {
                    const widthPct = Math.max(
                      4,
                      Math.min(100, (Math.abs(item.deltaX) / maxImpactAbs) * 100),
                    );
                    const isNeg = item.deltaX < 0;
                    const rowClass =
                      "w-full rounded border border-hairline bg-obsidian/80 px-2 py-1.5 text-left transition " +
                      (item.roiId ? "hover:border-signalCyan/50 cursor-pointer" : "cursor-default");

                    return (
                      <button
                        key={item.nodeId}
                        type="button"
                        onClick={() => {
                          if (item.roiId) onSelectRoi(item.roiId);
                        }}
                        className={rowClass}
                      >
                        <div className="flex items-center justify-between gap-2 font-mono text-[10px]">
                          <span className="truncate font-semibold text-white">
                            {item.nodeId}
                            {item.roiId && (
                              <span className="ml-1.5 text-[9px] text-signalCyan">ROI</span>
                            )}
                          </span>
                          <span
                            className={`shrink-0 font-semibold ${
                              isNeg ? "text-signalCrimson" : "text-signalEmerald"
                            }`}
                          >
                            {item.deltaX >= 0 ? "+" : ""}
                            {item.deltaX.toFixed(4)}
                          </span>
                        </div>
                        <div className="mt-1 h-1 w-full overflow-hidden rounded bg-panel">
                          <div
                            className={`h-full ${isNeg ? "bg-signalCrimson/80" : "bg-signalEmerald/80"}`}
                            style={{ width: `${widthPct}%` }}
                          />
                        </div>
                        <div className="mt-0.5 truncate text-[9px] text-textMuted">
                          {item.label} · {item.nodeType}
                        </div>
                      </button>
                    );
                  })}
                </div>
              </div>

              {/* Next Confirming/Refuting Satellite Overpasses */}
              <div>
                <div className="mb-1.5 flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-signalCyan">
                  <Orbit className="h-3.5 w-3.5" />
                  <span>Next Overpasses to Confirm/Refute</span>
                </div>
                {confirmingOverpasses.length === 0 ? (
                  <div className="rounded border border-dashed border-hairline bg-obsidian/50 px-2.5 py-3 font-mono text-[10px] text-textMuted">
                    No scheduled overpasses matched impacted ROIs in current horizon.
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    {confirmingOverpasses.map((p) => (
                      <button
                        key={p.pass_id}
                        type="button"
                        onClick={() => onSelectRoi(p.roi_id)}
                        className="w-full rounded border border-hairline bg-obsidian/80 px-2.5 py-2 text-left transition hover:border-signalCyan/50"
                      >
                        <div className="flex items-center justify-between gap-2 font-mono text-[10px]">
                          <span className="truncate font-semibold text-white">
                            {roiNameById.get(p.roi_id) ?? p.roi_id}
                          </span>
                          <span
                            className={`shrink-0 rounded border px-1 py-0.2 text-[8px] font-semibold ${
                              p.recommended_modality === "FORCE_SAR_S5P"
                                ? "border-signalAmber/50 bg-signalAmber/10 text-signalAmber"
                                : p.recommended_modality === "OPTICAL_OK"
                                  ? "border-signalEmerald/50 bg-signalEmerald/10 text-signalEmerald"
                                  : "border-hairline bg-panelAlt text-textMuted"
                            }`}
                          >
                            {p.recommended_modality}
                          </span>
                        </div>
                        <div className="mt-1 flex items-center justify-between font-mono text-[9px] text-textMuted">
                          <span>{p.satellite_name}</span>
                          <span>
                            {formatUtcShort(p.tca_utc)} · cloud{" "}
                            {p.cloud_cover_forecast_pct !== null
                              ? `${Math.round(p.cloud_cover_forecast_pct)}%`
                              : "N/A"}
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
