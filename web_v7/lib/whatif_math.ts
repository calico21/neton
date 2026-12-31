/**
 * Pure client-side copy-on-write damped Leontief What-If propagation.
 * Uses Neumann power series sum_{k=0..K} (gamma * W_eff)^k s_0, guaranteed
 * convergent when spectral radius rho(gamma * W_eff) <= 0.90.
 * Never mutates input graph payload.
 */

import type { AtlasChannel, GlobalAtlasPayload, GraphCausalPayload } from "./types";

export interface WhatIfResult {
  branchId: string;
  shockNodeId: string;
  shockMagnitude: number;
  gammaUsed: number;
  deltaByNode: Record<string, number>;
  topImpacted: Array<{ nodeId: string; label: string; nodeType: string; deltaX: number; roiId: string | null }>;
  totalAbsPropagation: number;
}

export interface AtlasShockHop {
  hop: number;
  nodes: Array<{ roiId: string; delta: number }>;
  edges: Array<{ edgeId: string; flow: number }>;
}

export interface AtlasShockResult {
  branchId: string;
  shockRoiId: string;
  shockRoiName: string;
  shockChannel: AtlasChannel;
  shockMagnitude: number; // e.g. -0.60 for -60%
  gammaUsed: number;
  effectiveRho: number;
  rhoCap: number;
  converged: boolean;
  deltaSupplyPctByRoi: Record<string, number>;
  deltaCostIndexByRoi: Record<string, number>;
  edgeStressById: Record<string, number>;
  hopByRoi: Record<string, number>;
  hops: AtlasShockHop[];
  affectedRois: Array<{
    roiId: string;
    name: string;
    category: string;
    hop: number;
    deltaSupplyPct: number;
    deltaCostIndex: number;
    linkedTickers: string[];
  }>;
  exposedTickers: Array<{ ticker: string; exposure: number }>;
  totalAffectedCount: number;
  avgDeltaSupplyPct: number;
  avgDeltaCostIndex: number;
}

const DEFAULT_RHO_CAP = 0.9;

/**
 * Power-iteration estimate of spectral radius rho(M) for a sparse matrix of directed edges.
 * Uses non-negative magnitudes |w_ij| (upper bound via Perron-Frobenius theorem) so cycles
 * with mixed signs are also guaranteed strictly stable.
 */
function estimateSpectralRadiusUpperBound(
  n: number,
  incoming: Array<Array<{ srcIdx: number; absW: number }>>,
  iters = 30,
): number {
  if (n === 0) return 0;
  let v = new Float64Array(n);
  const inv = 1 / Math.sqrt(n);
  for (let i = 0; i < n; i++) v[i] = inv;

  let rho = 0;
  for (let it = 0; it < iters; it++) {
    const next = new Float64Array(n);
    let normSq = 0;
    for (let dst = 0; dst < n; dst++) {
      let acc = 0;
      for (const e of incoming[dst]) {
        acc += e.absW * v[e.srcIdx];
      }
      next[dst] = acc;
      normSq += acc * acc;
    }
    const norm = Math.sqrt(normSq);
    if (norm < 1e-12) return 0;
    let rayleigh = 0;
    for (let i = 0; i < n; i++) {
      next[i] /= norm;
      rayleigh += next[i] * v[i];
    }
    rho = norm;
    v = next;
    if (it > 8 && Math.abs(rayleigh - 1) < 1e-6) break;
  }
  return rho;
}

/**
 * Pure copy-on-write damped Leontief shock simulator over the 320+ ROI Global Atlas.
 * Enforces strict spectral radius stability rho(gamma * W_eff) <= 0.90 (auto-scales gamma
 * downward on cyclic graphs if required) and emits hop-by-hop wave arrays for visualization.
 */
export function simulateAtlasShock(
  atlas: GlobalAtlasPayload,
  shockRoiId: string,
  shockMagnitude: number,
  options?: {
    channel?: AtlasChannel;
    maxHops?: number;
    gamma?: number;
    rhoCap?: number;
  },
): AtlasShockResult {
  const channel: AtlasChannel = options?.channel ?? "supply_volume";
  const maxHops = Math.max(1, Math.min(8, options?.maxHops ?? 4));
  const rhoCap = Math.min(DEFAULT_RHO_CAP, options?.rhoCap ?? DEFAULT_RHO_CAP);
  const requestedGamma = options?.gamma ?? 0.65;

  const n = atlas.rois.length;
  const roiIdx = new Map<string, number>();
  atlas.rois.forEach((r, i) => roiIdx.set(r.roi_id, i));
  const seedIdx = roiIdx.get(shockRoiId);

  // Build effective transmission matrix W_eff before damping gamma
  // Low substitutability sigma amplifies transmission; high buffer/importance softens slightly.
  const incomingRaw: Array<Array<{ srcIdx: number; absW: number; signedW: number; edgeId: string }>> =
    Array.from({ length: n }, () => []);

  for (const e of atlas.edges) {
    const s = roiIdx.get(e.src);
    const d = roiIdx.get(e.dst);
    if (s === undefined || d === undefined || s === d) continue;

    // Channel alignment boost so chosen shock type propagates strongest along matching arcs
    const chMult =
      e.channel === channel
        ? 1.0
        : channel === "regulatory_access"
          ? 0.72
          : 0.58;
    const subAmp = Math.max(0.25, 1.0 - 0.65 * Math.min(1, Math.max(0, e.substitutability_sigma)));
    const wBase = e.weight * subAmp * chMult;
    incomingRaw[d].push({
      srcIdx: s,
      absW: Math.abs(wBase),
      signedW: wBase,
      edgeId: e.edge_id,
    });
  }

  // Enforce strict rho(gamma * W_eff) <= rhoCap
  const rawRho = estimateSpectralRadiusUpperBound(n, incomingRaw, 35);
  let gammaUsed = requestedGamma;
  if (rawRho * gammaUsed > rhoCap && rawRho > 1e-9) {
    gammaUsed = (rhoCap * 0.98) / rawRho;
  }
  const effectiveRho = Number((rawRho * gammaUsed).toFixed(6));

  const totalDelta = new Float64Array(n);
  const hopByIdx = new Int32Array(n).fill(-1);
  const edgeStressById: Record<string, number> = {};
  const hops: AtlasShockHop[] = [];

  let term = new Float64Array(n);
  if (seedIdx !== undefined) {
    term[seedIdx] = shockMagnitude;
    totalDelta[seedIdx] = shockMagnitude;
    hopByIdx[seedIdx] = 0;
  }

  let converged = true;
  for (let k = 1; k <= maxHops; k++) {
    const next = new Float64Array(n);
    const hopNodes: Array<{ roiId: string; delta: number }> = [];
    const hopEdges: Array<{ edgeId: string; flow: number }> = [];
    let maxStep = 0;

    for (let dst = 0; dst < n; dst++) {
      let acc = 0;
      for (const edge of incomingRaw[dst]) {
        const contrib = gammaUsed * edge.signedW * term[edge.srcIdx];
        if (Math.abs(contrib) > 0.005) {
          const absFlow = Math.abs(contrib);
          edgeStressById[edge.edgeId] = Math.max(
            edgeStressById[edge.edgeId] ?? 0,
            Number(Math.min(1, absFlow).toFixed(4)),
          );
          hopEdges.push({ edgeId: edge.edgeId, flow: Number(absFlow.toFixed(4)) });
        }
        acc += contrib;
      }
      if (Math.abs(acc) > 1e-6) {
        next[dst] = acc;
        totalDelta[dst] += acc;
        if (hopByIdx[dst] === -1 && Math.abs(acc) >= 0.008) {
          hopByIdx[dst] = k;
        }
        if (Math.abs(acc) >= 0.008) {
          hopNodes.push({
            roiId: atlas.rois[dst].roi_id,
            delta: Number(acc.toFixed(4)),
          });
        }
        if (Math.abs(acc) > maxStep) maxStep = Math.abs(acc);
      }
    }

    hopNodes.sort((a, b) => Math.abs(b.delta) - Math.abs(a.delta));
    hopEdges.sort((a, b) => b.flow - a.flow);
    if (hopNodes.length > 0 || hopEdges.length > 0) {
      hops.push({ hop: k, nodes: hopNodes, edges: hopEdges });
    }
    term = next;
    if (maxStep > 10) converged = false;
    if (maxStep < 1e-5) break;
  }

  const deltaSupplyPctByRoi: Record<string, number> = {};
  const deltaCostIndexByRoi: Record<string, number> = {};
  const hopByRoi: Record<string, number> = {};
  const affectedRois: AtlasShockResult["affectedRois"] = [];
  const tickerExposure = new Map<string, number>();

  for (let i = 0; i < n; i++) {
    const val = totalDelta[i];
    if (Math.abs(val) < 0.008) continue;
    const roi = atlas.rois[i];
    // Supply disruption is negative %, input cost pressure is positive index points
    const rawSupply = channel === "input_cost" ? -Math.abs(val) * 55 : val * 100;
    const deltaSupplyPct = Number(Math.max(-100, Math.min(100, rawSupply)).toFixed(1));
    const deltaCostIndex = Number(
      Math.max(0, Math.min(250, Math.abs(val) * (channel === "input_cost" ? 135 : 68))).toFixed(1),
    );
    deltaSupplyPctByRoi[roi.roi_id] = deltaSupplyPct;
    deltaCostIndexByRoi[roi.roi_id] = deltaCostIndex;
    const h = hopByIdx[i] >= 0 ? hopByIdx[i] : 1;
    hopByRoi[roi.roi_id] = h;
    affectedRois.push({
      roiId: roi.roi_id,
      name: roi.name,
      category: roi.category,
      hop: h,
      deltaSupplyPct,
      deltaCostIndex,
      linkedTickers: roi.linked_tickers,
    });
    for (const tk of roi.linked_tickers) {
      tickerExposure.set(tk, (tickerExposure.get(tk) ?? 0) + Math.abs(val));
    }
  }

  affectedRois.sort((a, b) => Math.abs(b.deltaSupplyPct) - Math.abs(a.deltaSupplyPct));
  const exposedTickers = Array.from(tickerExposure.entries())
    .map(([ticker, exposure]) => ({ ticker, exposure: Number(exposure.toFixed(3)) }))
    .sort((a, b) => b.exposure - a.exposure)
    .slice(0, 12);

  const avgDeltaSupplyPct =
    affectedRois.length > 0
      ? Number(
          (
            affectedRois.reduce((acc, r) => acc + r.deltaSupplyPct, 0) /
            affectedRois.length
          ).toFixed(1),
        )
      : 0;
  const avgDeltaCostIndex =
    affectedRois.length > 0
      ? Number(
          (
            affectedRois.reduce((acc, r) => acc + r.deltaCostIndex, 0) /
            affectedRois.length
          ).toFixed(1),
        )
      : 0;

  const shockRoiName = seedIdx !== undefined ? atlas.rois[seedIdx].name : shockRoiId;

  return {
    branchId: `atlas_whatif_${shockRoiId}_${Math.round(Math.abs(shockMagnitude) * 100)}_${Date.now()}`,
    shockRoiId,
    shockRoiName,
    shockChannel: channel,
    shockMagnitude,
    gammaUsed: Number(gammaUsed.toFixed(4)),
    effectiveRho,
    rhoCap,
    converged,
    deltaSupplyPctByRoi,
    deltaCostIndexByRoi,
    edgeStressById,
    hopByRoi,
    hops,
    affectedRois,
    exposedTickers,
    totalAffectedCount: affectedRois.length,
    avgDeltaSupplyPct,
    avgDeltaCostIndex,
  };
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
