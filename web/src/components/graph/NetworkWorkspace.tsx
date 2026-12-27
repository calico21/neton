import { useEffect, useMemo, useRef, useState } from "react";
import {
  forceCenter,
  forceCollide,
  forceLink,
  forceManyBody,
  forceSimulation,
  forceX,
  forceY,
  type SimulationLinkDatum,
  type SimulationNodeDatum,
} from "d3-force";
import { Minus, Network, Plus, RotateCcw, Search, ShieldAlert } from "lucide-react";
import { formatCompactNum, groupColor, groupLabel } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { GraphEdge, GraphGroup, GraphNode } from "../../types/api";

interface SimNode extends SimulationNodeDatum, GraphNode {
  x: number;
  y: number;
}

interface SimLink extends SimulationLinkDatum<SimNode> {
  id: string;
  relation: string;
  group: GraphGroup;
  score: number | null;
}

const ALL_GROUPS: GraphGroup[] = [
  "sanctions",
  "corporate",
  "ew",
  "seismic_infra",
  "clusters",
];

function nodeShape(kind: GraphNode["kind"], r: number): string {
  if (kind === "alert") return `M 0 ${-r} L ${r} 0 L 0 ${r} L ${-r} 0 Z`;
  if (kind === "gpsjam") {
    const pts = Array.from({ length: 6 }, (_, i) => {
      const ang = (Math.PI / 3) * i - Math.PI / 6;
      return `${(Math.cos(ang) * r).toFixed(1)} ${(Math.sin(ang) * r).toFixed(1)}`;
    });
    return `M ${pts.join(" L ")} Z`;
  }
  return "";
}

export function NetworkWorkspace() {
  const graphData = useTerminalStore((s) => s.graphData);
  const selection = useTerminalStore((s) => s.selection);
  const setSelection = useTerminalStore((s) => s.setSelection);
  const inspectorOpen = useTerminalStore((s) => s.inspectorOpen);
  const setHoverTooltip = useTerminalStore((s) => s.setHoverTooltip);

  const [activeGroup, setActiveGroup] = useState<GraphGroup | "all">("all");
  const [searchQ, setSearchQ] = useState("");
  const [hoveredId, setHoveredId] = useState<string | null>(null);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const [tick, setTick] = useState(0);
  const [seed, setSeed] = useState(0);

  const draggingRef = useRef<{
    type: "pan" | "node";
    nodeId?: string;
    startX: number;
    startY: number;
    origX: number;
    origY: number;
  } | null>(null);

  const simNodesRef = useRef<SimNode[]>([]);
  const simLinksRef = useRef<SimLink[]>([]);
  const svgRef = useRef<SVGSVGElement | null>(null);

  const { filteredNodes, filteredEdges } = useMemo(() => {
    if (!graphData) return { filteredNodes: [] as GraphNode[], filteredEdges: [] as GraphEdge[] };
    const q = searchQ.trim().toLowerCase();
    const nodes = graphData.nodes.filter((n) => {
      if (activeGroup !== "all" && n.group !== activeGroup) return false;
      if (q && !n.label.toLowerCase().includes(q) && !n.sublabel.toLowerCase().includes(q))
        return false;
      return true;
    });
    const idSet = new Set(nodes.map((n) => n.id));
    const edges = graphData.edges.filter((e) => idSet.has(e.source) && idSet.has(e.target));
    return { filteredNodes: nodes, filteredEdges: edges };
  }, [graphData, activeGroup, searchQ]);

  useEffect(() => {
    const w = 1000;
    const h = 620;
    const presentGroups = Array.from(new Set(filteredNodes.map((n) => n.group)));
    const groupTarget = (g: GraphGroup): { cx: number; cy: number } => {
      if (activeGroup !== "all" || presentGroups.length <= 1) {
        return { cx: w / 2, cy: h / 2 };
      }
      const idx = Math.max(0, presentGroups.indexOf(g));
      const ang = (idx / presentGroups.length) * Math.PI * 2 - Math.PI / 2;
      return {
        cx: w / 2 + Math.cos(ang) * 215,
        cy: h / 2 + Math.sin(ang) * 145,
      };
    };

    const nodes: SimNode[] = filteredNodes.map((n, i) => {
      const { cx, cy } = groupTarget(n.group);
      return {
        ...n,
        x: cx + Math.cos(i * 2.1) * 40,
        y: cy + Math.sin(i * 2.1) * 40,
      };
    });
    const links: SimLink[] = filteredEdges.map((e) => ({
      id: e.id,
      source: e.source,
      target: e.target,
      relation: e.relation,
      group: e.group,
      score: e.score,
    }));

    simNodesRef.current = nodes;
    simLinksRef.current = links;

    const sim = forceSimulation<SimNode>(nodes)
      .force(
        "link",
        forceLink<SimNode, SimLink>(links)
          .id((d) => d.id)
          .distance(activeGroup === "all" ? 58 : 88)
          .strength(0.85)
      )
      .force("charge", forceManyBody().strength(activeGroup === "all" ? -110 : -190).distanceMax(260))
      .force("x", forceX<SimNode>((d) => groupTarget(d.group).cx).strength(activeGroup === "all" ? 0.14 : 0.08))
      .force("y", forceY<SimNode>((d) => groupTarget(d.group).cy).strength(activeGroup === "all" ? 0.16 : 0.09))
      .force("center", forceCenter(w / 2, h / 2))
      .force(
        "collide",
        forceCollide<SimNode>().radius((d) => (d.kind === "company" || d.kind === "sanction" ? 28 : 20))
      )
      .alpha(1);

    // Pre-warm and auto-fit settled bounding box into the canvas with generous padding
    sim.stop();
    for (let i = 0; i < 160; i++) sim.tick();
    if (nodes.length > 0) {
      let minX = Infinity,
        maxX = -Infinity,
        minY = Infinity,
        maxY = -Infinity;
      for (const n of nodes) {
        if (n.x < minX) minX = n.x;
        if (n.x > maxX) maxX = n.x;
        if (n.y < minY) minY = n.y;
        if (n.y > maxY) maxY = n.y;
      }
      const bw = Math.max(120, maxX - minX);
      const bh = Math.max(120, maxY - minY);
      const scale = Math.min(1.18, Math.max(0.45, Math.min((w - 150) / bw, (h - 140) / bh)));
      const midX = (minX + maxX) / 2;
      const midY = (minY + maxY) / 2;
      for (const n of nodes) {
        n.x = w / 2 + (n.x - midX) * scale;
        n.y = h / 2 + (n.y - midY) * scale;
      }
    }
    setPan({ x: 0, y: 0 });
    setZoom(1);
    setTick((t) => (t + 1) % 100_000);

    return () => {
      sim.stop();
    };
  }, [filteredNodes, filteredEdges, activeGroup, seed]);

  const selectedGraphId =
    selection?.kind === "graph_node"
      ? selection.data.id
      : selection?.kind === "alert"
      ? `alert:${selection.data.id}`
      : selection?.kind === "sanction"
      ? `sanction:${selection.data.entry_key}`
      : null;

  const focusId = hoveredId ?? selectedGraphId;

  const neighborSet = useMemo(() => {
    const set = new Set<string>();
    if (!focusId) return set;
    set.add(focusId);
    for (const e of filteredEdges) {
      if (e.source === focusId) set.add(e.target);
      if (e.target === focusId) set.add(e.source);
    }
    return set;
  }, [focusId, filteredEdges]);

  const groupCounts = useMemo(() => {
    const map: Record<string, number> = {};
    for (const n of graphData?.nodes ?? []) {
      map[n.group] = (map[n.group] ?? 0) + 1;
    }
    return map;
  }, [graphData]);

  const sanctionsSummary = graphData?.stats.sanctions_summary;
  const schemaEntries = useMemo(
    () =>
      Object.entries(sanctionsSummary?.by_schema_type ?? {}).sort((a, b) => b[1] - a[1]),
    [sanctionsSummary]
  );

  // Trigger render using tick
  void tick;
  const nodes = simNodesRef.current;
  const links = simLinksRef.current;

  const handleSvgPointerDown = (e: React.PointerEvent<SVGSVGElement>) => {
    if ((e.target as Element).closest(".graph-node-g")) return;
    draggingRef.current = {
      type: "pan",
      startX: e.clientX,
      startY: e.clientY,
      origX: pan.x,
      origY: pan.y,
    };
  };

  const handleNodePointerDown = (e: React.PointerEvent<SVGGElement>, node: SimNode) => {
    e.stopPropagation();
    draggingRef.current = {
      type: "node",
      nodeId: node.id,
      startX: e.clientX,
      startY: e.clientY,
      origX: node.x,
      origY: node.y,
    };
  };

  const handlePointerMove = (e: React.PointerEvent<SVGSVGElement>) => {
    const drag = draggingRef.current;
    if (!drag) return;
    const dx = e.clientX - drag.startX;
    const dy = e.clientY - drag.startY;
    if (drag.type === "pan") {
      setPan({ x: drag.origX + dx, y: drag.origY + dy });
    } else if (drag.type === "node" && drag.nodeId) {
      const target = simNodesRef.current.find((n) => n.id === drag.nodeId);
      if (target) {
        target.x = drag.origX + dx / zoom;
        target.y = drag.origY + dy / zoom;
        setTick((t) => t + 1);
      }
    }
  };

  const handlePointerUp = () => {
    draggingRef.current = null;
  };

  return (
    <div className={`workspace-canvas-page ${inspectorOpen ? "inspector-open" : ""}`}>
      {/* Top Toolbar + OFAC SDN Summary Bar */}
      <div className="panel-card glass" style={{ padding: "10px 14px", gap: 8, flexShrink: 0 }}>
        <div className="panel-header">
          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            <span className="panel-title">
              <Network size={15} color="#38bdf8" />
              Link Analysis Graph
            </span>
            <span className="badge badge-cyan">{filteredNodes.length} nodes</span>
            <span className="badge">{filteredEdges.length} edges</span>
            {sanctionsSummary && (
              <span className="badge badge-critical">
                <ShieldAlert size={11} />
                {sanctionsSummary.total_entries.toLocaleString("en-US")} OFAC SDN (
                {sanctionsSummary.linked_entities.toLocaleString("en-US")} linked)
              </span>
            )}
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
            <div style={{ position: "relative" }}>
              <Search
                size={12}
                color="#6c829d"
                style={{ position: "absolute", left: 8, top: 6 }}
              />
              <input
                className="time-input"
                style={{ width: 175, paddingLeft: 25 }}
                placeholder="Filter nodes…"
                value={searchQ}
                onChange={(e) => setSearchQ(e.target.value)}
              />
            </div>
            <button
              type="button"
              className="btn btn-xs btn-icon"
              title="Zoom in"
              onClick={() => setZoom((z) => Math.min(2.6, z + 0.2))}
            >
              <Plus size={12} />
            </button>
            <button
              type="button"
              className="btn btn-xs btn-icon"
              title="Zoom out"
              onClick={() => setZoom((z) => Math.max(0.45, z - 0.2))}
            >
              <Minus size={12} />
            </button>
            <button
              type="button"
              className="btn btn-xs"
              onClick={() => {
                setZoom(1);
                setPan({ x: 0, y: 0 });
                setSeed((s) => s + 1);
              }}
            >
              <RotateCcw size={11} />
              Reset
            </button>
          </div>
        </div>

        {/* Cluster Filter Pills + OFAC Schema Breakdown */}
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
          <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
            <button
              type="button"
              className={`btn btn-xs ${activeGroup === "all" ? "btn-active" : ""}`}
              onClick={() => setActiveGroup("all")}
            >
              All ({graphData?.nodes.length ?? 0})
            </button>
            {ALL_GROUPS.map((g) => (
              <button
                key={g}
                type="button"
                className={`btn btn-xs ${activeGroup === g ? "btn-active" : ""}`}
                onClick={() => setActiveGroup(g)}
              >
                <span
                  style={{
                    width: 7,
                    height: 7,
                    borderRadius: "50%",
                    background: groupColor(g),
                  }}
                />
                {groupLabel(g)} ({groupCounts[g] ?? 0})
              </button>
            ))}
          </div>

          {schemaEntries.length > 0 && (
            <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
              <span className="eyebrow" style={{ fontSize: 8.5 }}>SDN:</span>
              {schemaEntries.slice(0, 5).map(([k, v]) => (
                <span key={k} className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                  {k} <strong style={{ color: "#fda4af" }}>{formatCompactNum(v)}</strong>
                </span>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* Interactive SVG Force Canvas */}
      <div
        className="glass"
        style={{
          flex: 1,
          position: "relative",
          borderRadius: "var(--r-md)",
          overflow: "hidden",
          background:
            "radial-gradient(circle at 50% 48%, rgba(14, 26, 44, 0.72) 0%, rgba(4, 7, 13, 0.96) 75%)",
        }}
      >
        {filteredNodes.length === 0 ? (
          <div className="empty-state" style={{ height: "100%" }}>
            No graph nodes match the active (T_v, T_k) slice or filter.
          </div>
        ) : (
          <svg
            ref={svgRef}
            width="100%"
            height="100%"
            viewBox="0 0 1000 620"
            style={{ cursor: "grab", userSelect: "none", display: "block" }}
            onPointerDown={handleSvgPointerDown}
            onPointerMove={handlePointerMove}
            onPointerUp={handlePointerUp}
            onPointerLeave={() => {
              handlePointerUp();
              setHoveredId(null);
              setHoverTooltip(null);
            }}
            onWheel={(e) => {
              e.preventDefault();
              const delta = e.deltaY > 0 ? -0.1 : 0.1;
              setZoom((z) => Math.max(0.45, Math.min(2.6, z + delta)));
            }}
          >
            <defs>
              <pattern id="neton-grid" width="36" height="36" patternUnits="userSpaceOnUse">
                <path
                  d="M 36 0 L 0 0 0 36"
                  fill="none"
                  stroke="rgba(148,178,214,0.045)"
                  strokeWidth="1"
                />
              </pattern>
            </defs>
            <rect width="1000" height="620" fill="url(#neton-grid)" />

            <g transform={`translate(${500 + pan.x}, ${310 + pan.y}) scale(${zoom}) translate(-500, -310)`}>
              {/* Edges */}
              {links.map((lk) => {
                const s = lk.source as SimNode;
                const t = lk.target as SimNode;
                if (typeof s !== "object" || typeof t !== "object") return null;
                const active =
                  !focusId || s.id === focusId || t.id === focusId;
                const stroke = groupColor(lk.group);
                const mx = (s.x + t.x) / 2;
                const my = (s.y + t.y) / 2 - 12;
                return (
                  <g key={lk.id} opacity={active ? 0.92 : 0.12}>
                    <path
                      d={`M ${s.x} ${s.y} Q ${mx} ${my} ${t.x} ${t.y}`}
                      fill="none"
                      stroke={stroke}
                      strokeWidth={active && focusId ? 2 : 1.15}
                      strokeOpacity={active && focusId ? 0.95 : 0.45}
                    />
                    {focusId && active && (
                      <text
                        x={mx}
                        y={my + 2}
                        textAnchor="middle"
                        fontSize="8.2"
                        fontFamily="JetBrains Mono Variable, ui-monospace, monospace"
                        fill="#e2e8f0"
                        stroke="#04070d"
                        strokeWidth={3}
                        paintOrder="stroke"
                      >
                        {lk.relation}
                      </text>
                    )}
                  </g>
                );
              })}

              {/* Nodes */}
              {nodes.map((n) => {
                const col = groupColor(n.group);
                const isSelected = selectedGraphId === n.id;
                const isActive = !focusId || neighborSet.has(n.id);
                const r =
                  n.kind === "alert"
                    ? 13
                    : n.kind === "company" || n.kind === "sanction"
                    ? 14
                    : n.kind === "vessel" || n.kind === "event"
                    ? 11
                    : 8.5;
                const shapePath = nodeShape(n.kind, r);
                const showLabel =
                  activeGroup !== "all" ||
                  n.kind === "company" ||
                  n.kind === "sanction" ||
                  n.kind === "vessel" ||
                  n.kind === "event" ||
                  (n.kind === "alert" && n.severity === "critical") ||
                  (focusId && isActive);

                return (
                  <g
                    key={n.id}
                    className="graph-node-g"
                    transform={`translate(${n.x}, ${n.y})`}
                    opacity={isActive ? 1 : 0.16}
                    style={{ cursor: "pointer" }}
                    onPointerDown={(e) => handleNodePointerDown(e, n)}
                    onClick={(e) => {
                      e.stopPropagation();
                      const rawNode = graphData?.nodes.find((x) => x.id === n.id);
                      if (rawNode) setSelection({ kind: "graph_node", data: rawNode }, true);
                    }}
                    onMouseEnter={(e) => {
                      setHoveredId(n.id);
                      setHoverTooltip({
                        x: e.clientX + 12,
                        y: e.clientY + 12,
                        text: `[${n.kind.toUpperCase()}] ${n.label}\n${n.sublabel}`,
                      });
                    }}
                    onMouseLeave={() => {
                      setHoveredId(null);
                      setHoverTooltip(null);
                    }}
                  >
                    {(isSelected || (n.kind === "alert" && n.severity === "critical")) && (
                      <circle
                        r={r + 6}
                        fill={col}
                        fillOpacity={isSelected ? 0.25 : 0.14}
                        stroke={col}
                        strokeOpacity={0.7}
                        strokeWidth={isSelected ? 1.8 : 1}
                      />
                    )}

                    {shapePath ? (
                      <path
                        d={shapePath}
                        fill={`${col}38`}
                        stroke={col}
                        strokeWidth={isSelected ? 2.4 : 1.7}
                      />
                    ) : n.kind === "company" || n.kind === "ticker" ? (
                      <rect
                        x={-r}
                        y={-r * 0.78}
                        width={r * 2}
                        height={r * 1.56}
                        rx={4}
                        fill={`${col}32`}
                        stroke={col}
                        strokeWidth={isSelected ? 2.4 : 1.7}
                      />
                    ) : (
                      <circle
                        r={r}
                        fill={`${col}32`}
                        stroke={col}
                        strokeWidth={isSelected ? 2.4 : 1.7}
                      />
                    )}

                    <circle r={2.2} fill="#f8fafc" />

                    {showLabel && (
                      <text
                        y={r + 12}
                        textAnchor="middle"
                        fontSize="9"
                        fontFamily="JetBrains Mono Variable, ui-monospace, monospace"
                        fill={isSelected ? "#ffffff" : "#dbeafe"}
                        stroke="#04070d"
                        strokeWidth={3.5}
                        paintOrder="stroke"
                        style={{ pointerEvents: "none" }}
                      >
                        {n.label.length > 22 ? `${n.label.slice(0, 21)}…` : n.label}
                      </text>
                    )}
                  </g>
                );
              })}
            </g>
          </svg>
        )}

        {/* Shape Legend Overlay */}
        <div
          className="glass"
          style={{
            position: "absolute",
            left: 12,
            bottom: 12,
            padding: "5px 10px",
            borderRadius: "var(--r-sm)",
            display: "flex",
            gap: 10,
            fontSize: 10,
            color: "var(--text-secondary)",
          }}
        >
          <span>◆ Alert</span>
          <span>⬡ GPSJam</span>
          <span>▭ Company / Ticker</span>
          <span>● Entity / Vessel / Filing</span>
          <span style={{ color: "var(--text-muted)" }}>Drag node · Scroll zoom · Click to inspect</span>
        </div>
      </div>
    </div>
  );
}
