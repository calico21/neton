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
  confidence: number;
  match_method?: string;
}

const ALL_GROUPS: GraphGroup[] = [
  "news_web",
  "geo_cooc",
  "sanctions",
  "corporate",
  "ew",
  "seismic_infra",
  "clusters",
];

type LinkClass = "news_entity" | "story_clusters" | "geo_cooc" | "sanctions" | "corporate";

const LINK_CLASSES: { id: LinkClass; label: string; relations: Set<string>; color: string }[] = [
  {
    id: "news_entity",
    label: "News ↔ Entity",
    relations: new Set(["MENTIONS_ENTITY", "IMPACTS_CHOKEPOINT", "AFFECTS_COUNTRY", "SUPPLY_CHAIN_EXPOSURE"]),
    color: "#c9ccd1",
  },
  {
    id: "story_clusters",
    label: "Story Clusters",
    relations: new Set(["SAME_STORY_CLUSTER", "CORROBORATES", "same_incident_cluster"]),
    color: "#9aa3ae",
  },
  {
    id: "geo_cooc",
    label: "Geo Co-occ",
    relations: new Set(["SPATIOTEMPORAL_NEAR", "infrastructure_exposure", "EW_INTERFERENCE"]),
    color: "#4f8a94",
  },
  {
    id: "sanctions",
    label: "Sanctions",
    relations: new Set(["SANCTION_MATCH", "TRACK_HIT"]),
    color: "#c93b43",
  },
  {
    id: "corporate",
    label: "Corporate",
    relations: new Set(["TRADED_AS", "FILED", "LEI_AFFILIATE", "DIRECT_PARENT", "ULTIMATE_PARENT", "SUBSIDIARY_OF"]),
    color: "#6f9e7e",
  },
];

function nodeShape(kind: GraphNode["kind"], r: number): string {
  if (kind === "alert" || kind === "chokepoint") return `M 0 ${-r} L ${r} 0 L 0 ${r} L ${-r} 0 Z`;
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
  const setHoverTooltip = useTerminalStore((s) => s.setHoverTooltip);

  const [activeGroup, setActiveGroup] = useState<GraphGroup | "all" | "cuba">("all");
  const [enabledClasses, setEnabledClasses] = useState<Set<LinkClass>>(
    () => new Set(["news_entity", "story_clusters", "geo_cooc", "sanctions", "corporate"])
  );
  const [minConf, setMinConf] = useState(0.45);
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

  const toggleClass = (id: LinkClass) =>
    setEnabledClasses((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const allowedRelations = useMemo(() => {
    const set = new Set<string>();
    for (const lc of LINK_CLASSES) {
      if (enabledClasses.has(lc.id)) {
        for (const r of lc.relations) set.add(r);
      }
    }
    return set;
  }, [enabledClasses]);

  const { filteredNodes, filteredEdges } = useMemo(() => {
    if (!graphData) return { filteredNodes: [] as GraphNode[], filteredEdges: [] as GraphEdge[] };
    const q = searchQ.trim().toLowerCase();
    const edgesBase = graphData.edges.filter((e) => {
      if (!allowedRelations.has(e.relation)) return false;
      const conf = e.confidence ?? e.score ?? 1;
      if (conf < minConf) return false;
      return true;
    });
    const connectedIds = new Set<string>();
    for (const e of edgesBase) {
      connectedIds.add(e.source);
      connectedIds.add(e.target);
    }

    const cubaRe = /cuba|havana|habana|mariel|matanzas|guant[aá]namo|felton|mufh|czib|alba-1|arimao|gaesa|ofac|lmt|noc|rtx|cl=f|ng=f|xle/i;
    const nodes = graphData.nodes.filter((n) => {
      if (activeGroup === "cuba") {
        if (!cubaRe.test(`${n.label} ${n.sublabel} ${n.id}`)) return false;
      } else if (activeGroup !== "all" && n.group !== activeGroup) {
        return false;
      }
      if (q && !n.label.toLowerCase().includes(q) && !n.sublabel.toLowerCase().includes(q))
        return false;
      if (enabledClasses.size < LINK_CLASSES.length && !connectedIds.has(n.id)) return false;
      return true;
    });
    const idSet = new Set(nodes.map((n) => n.id));
    const edges = edgesBase.filter((e) => idSet.has(e.source) && idSet.has(e.target));
    return { filteredNodes: nodes, filteredEdges: edges };
  }, [graphData, activeGroup, searchQ, allowedRelations, enabledClasses.size, minConf]);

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
        cx: w / 2 + Math.cos(ang) * 230,
        cy: h / 2 + Math.sin(ang) * 155,
      };
    };

    const nodes: SimNode[] = filteredNodes.map((n, i) => {
      const { cx, cy } = groupTarget(n.group);
      return {
        ...n,
        x: cx + Math.cos(i * 2.1) * 42,
        y: cy + Math.sin(i * 2.1) * 42,
      };
    });
    const links: SimLink[] = filteredEdges.map((e) => ({
      id: e.id,
      source: e.source,
      target: e.target,
      relation: e.relation,
      group: e.group,
      score: e.score,
      confidence: e.confidence ?? e.score ?? 1,
      match_method: e.match_method,
    }));

    simNodesRef.current = nodes;
    simLinksRef.current = links;

    const sim = forceSimulation<SimNode>(nodes)
      .force(
        "link",
        forceLink<SimNode, SimLink>(links)
          .id((d) => d.id)
          .distance(activeGroup === "all" ? 56 : 86)
          .strength(0.85)
      )
      .force("charge", forceManyBody().strength(activeGroup === "all" ? -95 : -170).distanceMax(250))
      .force("x", forceX<SimNode>((d) => groupTarget(d.group).cx).strength(activeGroup === "all" ? 0.16 : 0.08))
      .force("y", forceY<SimNode>((d) => groupTarget(d.group).cy).strength(activeGroup === "all" ? 0.18 : 0.09))
      .force("center", forceCenter(w / 2, h / 2))
      .force("collide", forceCollide<SimNode>().radius((d) => (d.kind === "company" || d.kind === "sanction" || d.kind === "chokepoint" ? 26 : 18)))
      .alpha(1);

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
      const scale = Math.min(1.15, Math.max(0.4, Math.min((w - 150) / bw, (h - 120) / bh)));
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
      : selection?.kind === "feed_item"
      ? `feed:${selection.data.logical_key}`
      : null;

  const focusId = hoveredId ?? selectedGraphId;

  // 1-hop & 2-hop neighborhood maps for clean multi-hop path highlighting
  const { hop1Set, hop2Set } = useMemo(() => {
    const h1 = new Set<string>();
    const h2 = new Set<string>();
    if (!focusId) return { hop1Set: h1, hop2Set: h2 };
    h1.add(focusId);
    for (const e of filteredEdges) {
      if (e.source === focusId) h1.add(e.target);
      if (e.target === focusId) h1.add(e.source);
    }
    for (const e of filteredEdges) {
      if (h1.has(e.source) && !h1.has(e.target)) h2.add(e.target);
      if (h1.has(e.target) && !h1.has(e.source)) h2.add(e.source);
    }
    return { hop1Set: h1, hop2Set: h2 };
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
    () => Object.entries(sanctionsSummary?.by_schema_type ?? {}).sort((a, b) => b[1] - a[1]),
    [sanctionsSummary]
  );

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

  return (
    <div className="workspace-canvas-page">
      {/* Top Toolbar */}
      <div
        style={{
          padding: "10px 16px",
          background: "var(--bg-panel)",
          borderBottom: "1px solid var(--border-subtle)",
          display: "flex",
          flexDirection: "column",
          gap: 9,
          flexShrink: 0,
        }}
      >
        <div className="panel-header">
          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            <span className="panel-title">
              <Network size={14} color="#9aa3b2" />
              Link Analysis
            </span>
            <span className="badge">{filteredNodes.length} nodes</span>
            <span className="badge">{filteredEdges.length} edges</span>
            {graphData?.stats.news_stats && (
              <span className="badge badge-teal">
                {graphData.stats.news_stats.cluster_count} clusters
              </span>
            )}
            {sanctionsSummary && (
              <span className="badge badge-critical">
                <ShieldAlert size={10} />
                {sanctionsSummary.total_entries.toLocaleString("en-US")} OFAC SDN (
                {sanctionsSummary.linked_entities.toLocaleString("en-US")} linked)
              </span>
            )}
          </div>

          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 5 }}>
              <span className="eyebrow" style={{ fontSize: 8.5 }}>
                Min Conf {minConf.toFixed(2)}
              </span>
              <input
                type="range"
                className="range-slider"
                style={{ width: 68 }}
                min={45}
                max={95}
                step={5}
                value={Math.round(minConf * 100)}
                onChange={(e) => setMinConf(Number(e.target.value) / 100)}
              />
            </div>
            <div style={{ position: "relative" }}>
              <Search size={11} color="#6b7280" style={{ position: "absolute", left: 7, top: 5.5 }} />
              <input
                className="time-input"
                style={{ width: 156, paddingLeft: 23 }}
                placeholder="Filter nodes…"
                value={searchQ}
                onChange={(e) => setSearchQ(e.target.value)}
              />
            </div>
            <button
              type="button"
              className="btn btn-xs btn-icon"
              onClick={() => setZoom((z) => Math.min(2.8, z + 0.2))}
              title="Zoom in"
            >
              <Plus size={11} />
            </button>
            <button
              type="button"
              className="btn btn-xs btn-icon"
              onClick={() => setZoom((z) => Math.max(0.4, z - 0.2))}
              title="Zoom out"
            >
              <Minus size={11} />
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
              <RotateCcw size={10} />
              Reset
            </button>
          </div>
        </div>

        {/* Cluster Filter Tabs + Link Class Toggles */}
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
          <div style={{ display: "flex", gap: 3, flexWrap: "wrap" }}>
            <button
              type="button"
              className={`btn btn-xs ${activeGroup === "all" ? "btn-active" : ""}`}
              onClick={() => setActiveGroup("all")}
            >
              All ({graphData?.nodes.length ?? 0})
            </button>
            <button
              type="button"
              className={`btn btn-xs ${activeGroup === "cuba" ? "btn-active" : ""}`}
              onClick={() => setActiveGroup("cuba")}
            >
              <span style={{ width: 6, height: 6, background: "#c93b43" }} />
              Cuba Theater
            </button>
            {ALL_GROUPS.map((g) => (
              <button
                key={g}
                type="button"
                className={`btn btn-xs ${activeGroup === g ? "btn-active" : ""}`}
                onClick={() => setActiveGroup(g)}
              >
                <span style={{ width: 6, height: 6, background: groupColor(g) }} />
                {groupLabel(g)} ({groupCounts[g] ?? 0})
              </button>
            ))}
          </div>

          <div style={{ display: "flex", gap: 3, flexWrap: "wrap", alignItems: "center" }}>
            <span className="eyebrow" style={{ fontSize: 8.5, marginRight: 2 }}>Links:</span>
            {LINK_CLASSES.map((lc) => {
              const on = enabledClasses.has(lc.id);
              return (
                <button
                  key={lc.id}
                  type="button"
                  className={`btn btn-xs ${on ? "btn-active" : ""}`}
                  style={{ opacity: on ? 1 : 0.45 }}
                  onClick={() => toggleClass(lc.id)}
                >
                  <span style={{ width: 6, height: 2, background: lc.color }} />
                  {lc.label}
                </button>
              );
            })}
          </div>
        </div>
      </div>

      {/* Flat Matte SVG Force Canvas */}
      <div
        style={{
          flex: 1,
          position: "relative",
          overflow: "hidden",
          background: "#090b0e",
        }}
      >
        {filteredNodes.length === 0 ? (
          <div className="empty-state" style={{ height: "100%" }}>
            No graph nodes match the active (T_v, T_k) slice or filters.
          </div>
        ) : (
          <svg
            width="100%"
            height="100%"
            viewBox="0 0 1000 620"
            style={{ cursor: "grab", userSelect: "none", display: "block" }}
            onPointerDown={handleSvgPointerDown}
            onPointerMove={handlePointerMove}
            onPointerUp={() => {
              draggingRef.current = null;
            }}
            onPointerLeave={() => {
              draggingRef.current = null;
              setHoveredId(null);
              setHoverTooltip(null);
            }}
            onWheel={(e) => {
              e.preventDefault();
              setZoom((z) => Math.max(0.4, Math.min(2.8, z + (e.deltaY > 0 ? -0.1 : 0.1))));
            }}
          >
            <defs>
              <pattern id="neton-matte-grid" width="40" height="40" patternUnits="userSpaceOnUse">
                <path
                  d="M 40 0 L 0 0 0 40"
                  fill="none"
                  stroke="#15191f"
                  strokeWidth="1"
                />
              </pattern>
            </defs>
            <rect width="1000" height="620" fill="url(#neton-matte-grid)" />

            <g transform={`translate(${500 + pan.x}, ${310 + pan.y}) scale(${zoom}) translate(-500, -310)`}>
              {links.map((lk) => {
                const s = lk.source as SimNode;
                const t = lk.target as SimNode;
                if (typeof s !== "object" || typeof t !== "object") return null;
                const isHop1 = !focusId || s.id === focusId || t.id === focusId;
                const isHop2 =
                  focusId &&
                  !isHop1 &&
                  ((hop1Set.has(s.id) && hop2Set.has(t.id)) ||
                    (hop1Set.has(t.id) && hop2Set.has(s.id)));
                const stroke = groupColor(lk.group);
                const mx = (s.x + t.x) / 2;
                const my = (s.y + t.y) / 2 - 10;
                return (
                  <g key={lk.id} opacity={isHop1 ? 0.9 : isHop2 ? 0.42 : 0.08}>
                    <path
                      d={`M ${s.x} ${s.y} Q ${mx} ${my} ${t.x} ${t.y}`}
                      fill="none"
                      stroke={stroke}
                      strokeWidth={isHop1 && focusId ? 1.8 : 1.0}
                      strokeOpacity={isHop1 && focusId ? 0.92 : 0.42}
                      strokeDasharray={lk.relation === "SAME_STORY_CLUSTER" ? "3 3" : undefined}
                    />
                    {focusId && isHop1 && (
                      <text
                        x={mx}
                        y={my + 2}
                        textAnchor="middle"
                        fontSize="7.6"
                        fontFamily="Inter Variable, system-ui, sans-serif"
                        fill="#e4e7eb"
                        stroke="#090b0e"
                        strokeWidth={3}
                        paintOrder="stroke"
                      >
                        {lk.relation} ({Math.round(lk.confidence * 100)}%)
                      </text>
                    )}
                  </g>
                );
              })}

              {nodes.map((n) => {
                const col = groupColor(n.group);
                const isSelected = selectedGraphId === n.id;
                const isH1 = !focusId || hop1Set.has(n.id);
                const isH2 = focusId && !isH1 && hop2Set.has(n.id);
                const r =
                  n.kind === "alert" || n.kind === "chokepoint"
                    ? 11.5
                    : n.kind === "company" || n.kind === "sanction"
                    ? 12
                    : n.kind === "vessel" || n.kind === "event"
                    ? 9.5
                    : 7.5;
                const shapePath = nodeShape(n.kind, r);
                const showLabel =
                  n.kind === "company" ||
                  n.kind === "sanction" ||
                  n.kind === "chokepoint" ||
                  n.kind === "vessel" ||
                  (n.kind === "alert" && n.severity === "critical") ||
                  (activeGroup !== "all" && filteredNodes.length <= 45) ||
                  (focusId && isH1);

                return (
                  <g
                    key={n.id}
                    className="graph-node-g"
                    transform={`translate(${n.x}, ${n.y})`}
                    opacity={isH1 ? 1 : isH2 ? 0.55 : 0.14}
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
                        r={r + 5}
                        fill="none"
                        stroke={isSelected ? "#e4e7eb" : col}
                        strokeWidth={isSelected ? 1.5 : 1}
                      />
                    )}

                    {shapePath ? (
                      <path
                        d={shapePath}
                        fill="#0f1216"
                        stroke={isSelected ? "#e4e7eb" : col}
                        strokeWidth={isSelected ? 2 : 1.5}
                      />
                    ) : n.kind === "company" || n.kind === "ticker" ? (
                      <rect
                        x={-r}
                        y={-r * 0.72}
                        width={r * 2}
                        height={r * 1.44}
                        fill="#0f1216"
                        stroke={isSelected ? "#e4e7eb" : col}
                        strokeWidth={isSelected ? 2 : 1.5}
                      />
                    ) : (
                      <circle
                        r={r}
                        fill="#0f1216"
                        stroke={isSelected ? "#e4e7eb" : col}
                        strokeWidth={isSelected ? 2 : 1.4}
                      />
                    )}

                    <circle r={1.8} fill={col} />

                    {showLabel && (
                      <text
                        y={r + 11}
                        textAnchor="middle"
                        fontSize="8.4"
                        fontFamily="Inter Variable, system-ui, sans-serif"
                        fill={isSelected ? "#ffffff" : "#c9ccd1"}
                        stroke="#090b0e"
                        strokeWidth={3}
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

        {/* Bottom hairline legend + OFAC SDN breakdown */}
        <div
          style={{
            position: "absolute",
            left: 14,
            right: 14,
            bottom: 12,
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            pointerEvents: "none",
            gap: 8,
            flexWrap: "wrap",
          }}
        >
          <div
            style={{
              padding: "4px 10px",
              background: "rgba(14,17,21,0.88)",
              borderRadius: "var(--r-sm)",
              fontSize: 10.5,
              color: "var(--text-muted)",
              display: "flex",
              gap: 12,
            }}
          >
            <span>◆ Alert / Chokepoint</span>
            <span>⬡ GPSJam</span>
            <span>▭ Company / Ticker</span>
            <span>● Feed / Entity / Vessel</span>
            <span>1–2 hop highlight</span>
          </div>
          {schemaEntries.length > 0 && (
            <div
              style={{
                padding: "4px 10px",
                background: "rgba(14,17,21,0.88)",
                borderRadius: "var(--r-sm)",
                fontSize: 10.5,
                color: "var(--text-muted)",
                display: "flex",
                gap: 10,
              }}
            >
              <span>OFAC SDN:</span>
              {schemaEntries.slice(0, 5).map(([k, v]) => (
                <span key={k}>
                  {k} <strong className="mono" style={{ color: "var(--sig-critical-soft)" }}>{formatCompactNum(v)}</strong>
                </span>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
