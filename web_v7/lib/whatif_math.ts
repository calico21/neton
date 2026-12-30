/**
 * Pure client-side copy-on-write damped Leontief What-If propagation.
 * Uses Neumann power series sum_{k=0..K} (gamma * W_eff)^k s_0, guaranteed
 * convergent when spectral radius rho(gamma * W_eff) <= 0.90.
 * Never mutates input graph payload.
 */

import type { GraphCausalPayload } from "./types";

export interface WhatIfResult {
  branchId: string;
  shockNodeId: string;
  shockMagnitude: number;
  gammaUsed: number;
  deltaByNode: Record<string, number>;
  topImpacted: Array<{ nodeId: string; label: string; nodeType: string; deltaX: number; roiId: string | null }>;
  totalAbsPropagation: number;
}

export function simulateClientWhatIf(
  graph: GraphCausalPayload,
  shockNodeId: string,
  shockMagnitude: number,
  options?: { iterations?: number; gammaOverride?: number },
): WhatIfResult {
  const iterations = options?.iterations ?? 12;
  const gammaUsed = Math.min(options?.gammaOverride ?? graph.gamma_damping, graph.gamma_damping);
  const nodeIndex = new Map<string, number>();
  graph.nodes.forEach((n, idx) => nodeIndex.set(n.node_id, idx));

  const n = graph.nodes.length;
  const s0 = new Float64Array(n);
  const seedIdx = nodeIndex.get(shockNodeId);
  if (seedIdx !== undefined) {
    s0[seedIdx] = shockMagnitude;
  }

  // Build adjacency list for sparse Neumann iteration: dst <- src * w_eff
  const incoming: Array<Array<{ srcIdx: number; wEff: number }>> = Array.from(
    { length: n },
    () => [],
  );
  for (const e of graph.edges) {
    const srcIdx = nodeIndex.get(e.src);
    const dstIdx = nodeIndex.get(e.dst);
    if (srcIdx === undefined || dstIdx === undefined || srcIdx === dstIdx) continue;
    const dstNode = graph.nodes[dstIdx];
    const bufferDamp = Math.max(0.05, 1.0 - Math.min(0.85, dstNode.buffer_b));
    const subDamp = Math.max(0.15, 1.0 - 0.5 * Math.min(1.0, Math.max(0.0, e.substitutability_sigma)));
    const wEff = gammaUsed * e.signed_weight * bufferDamp * subDamp;
    incoming[dstIdx].push({ srcIdx, wEff });
  }

  const total = new Float64Array(n);
  let term = new Float64Array(s0);
  for (let i = 0; i < n; i++) total[i] = term[i];

  for (let k = 0; k < iterations; k++) {
    const next = new Float64Array(n);
    let maxAbs = 0;
    for (let dst = 0; dst < n; dst++) {
      let acc = 0;
      for (const edge of incoming[dst]) {
        acc += edge.wEff * term[edge.srcIdx];
      }
      next[dst] = acc;
      if (Math.abs(acc) > maxAbs) maxAbs = Math.abs(acc);
    }
    for (let i = 0; i < n; i++) total[i] += next[i];
    term = next;
    if (maxAbs < 1e-6) break;
  }

  const deltaByNode: Record<string, number> = {};
  let totalAbs = 0;
  const ranked: WhatIfResult["topImpacted"] = [];
  for (let i = 0; i < n; i++) {
    const val = Number(total[i].toFixed(4));
    const node = graph.nodes[i];
    if (Math.abs(val) > 1e-4) {
      deltaByNode[node.node_id] = val;
      totalAbs += Math.abs(val);
      ranked.push({
        nodeId: node.node_id,
        label: node.label,
        nodeType: node.node_type,
        deltaX: val,
        roiId: node.roi_id,
      });
    }
  }
  ranked.sort((a, b) => Math.abs(b.deltaX) - Math.abs(a.deltaX));

  return {
    branchId: `whatif_${shockNodeId}_${Math.round(shockMagnitude * 100)}_${Date.now()}`,
    shockNodeId,
    shockMagnitude,
    gammaUsed,
    deltaByNode,
    topImpacted: ranked.slice(0, 18),
    totalAbsPropagation: Number(totalAbs.toFixed(4)),
  };
}
