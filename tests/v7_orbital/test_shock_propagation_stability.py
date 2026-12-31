"""Spectral stability & copy-on-write convergence tests for the Atlas What-If Shock Simulator."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

REPO_ROOT = Path("/home/alexr/Neton_v7")
WHATIF_TS = REPO_ROOT / "web_v7" / "lib" / "whatif_math.ts"
ATLAS_WEB = REPO_ROOT / "web_v7" / "public" / "global_atlas.json"


def test_shock_simulator_spectral_radius_cap_on_cyclic_subgraph() -> None:
    js_driver = f"""
import {{ simulateAtlasShock }} from "file://{WHATIF_TS}";

const makeRoi = (id) => ({{
  roi_id: id,
  name: id,
  country_iso: "XX",
  country: "XX",
  region: "Test",
  category: "chokepoint",
  sub_sector: "strait",
  lat: 10,
  lon: 20,
  bbox: [19, 9, 21, 11],
  h3_r5: "853e602bfffffff",
  h3_r7: "873e60286ffffff",
  monitoring_tier: "STRATEGIC_ATLAS",
  importance: 5,
  default_alt_m: 45000,
  linked_tickers: ["TST"],
  linked_node_ids: [],
  un_locode: null,
  qid: null,
  notes: "",
}});

// Strongly cyclic amplification graph with weights > 1.0 (would explode without rho <= 0.90 cap)
const cyclicAtlas = {{
  schema_version: "test",
  generated_at_utc: "2026-12-31T00:00:00Z",
  generator: "test",
  count_total: 4,
  count_by_tier: {{ ACTIVE_CHIP: 0, STRATEGIC_ATLAS: 4 }},
  count_by_category: {{ chokepoint: 4, port: 0, semiconductor: 0, energy: 0, minerals: 0, ai_power_space: 0 }},
  edge_count: 4,
  edge_count_by_channel: {{}},
  edge_count_by_mode: {{}},
  sha256: "0",
  rois: [makeRoi("roi_a"), makeRoi("roi_b"), makeRoi("roi_c"), makeRoi("roi_d")],
  edges: [
    {{ edge_id: "e1", src: "roi_a", dst: "roi_b", channel: "supply_volume", mode: "maritime", weight: 1.0, substitutability_sigma: 0.0, lag_days: 1, commodity: "oil", rationale: "cyc" }},
    {{ edge_id: "e2", src: "roi_b", dst: "roi_c", channel: "supply_volume", mode: "maritime", weight: 1.0, substitutability_sigma: 0.0, lag_days: 1, commodity: "oil", rationale: "cyc" }},
    {{ edge_id: "e3", src: "roi_c", dst: "roi_d", channel: "supply_volume", mode: "maritime", weight: 1.0, substitutability_sigma: 0.0, lag_days: 1, commodity: "oil", rationale: "cyc" }},
    {{ edge_id: "e4", src: "roi_d", dst: "roi_a", channel: "supply_volume", mode: "maritime", weight: 1.0, substitutability_sigma: 0.0, lag_days: 1, commodity: "oil", rationale: "cyc" }},
    {{ edge_id: "e5", src: "roi_b", dst: "roi_a", channel: "supply_volume", mode: "maritime", weight: 0.95, substitutability_sigma: 0.0, lag_days: 1, commodity: "oil", rationale: "fb" }},
    {{ edge_id: "e6", src: "roi_c", dst: "roi_b", channel: "supply_volume", mode: "maritime", weight: 0.95, substitutability_sigma: 0.0, lag_days: 1, commodity: "oil", rationale: "fb" }},
  ],
}};

const before = JSON.stringify(cyclicAtlas);
const res = simulateAtlasShock(cyclicAtlas, "roi_a", -0.8, {{ channel: "supply_volume", maxHops: 8, gamma: 1.2 }});
const after = JSON.stringify(cyclicAtlas);

if (before !== after) throw new Error("MUTATED_INPUT");
if (!res.converged) throw new Error("DID_NOT_CONVERGE");
if (!(res.effectiveRho <= 0.90 + 1e-6)) throw new Error("RHO_EXCEEDED_090:" + res.effectiveRho);
if (res.affectedRois.length < 4) throw new Error("MISSING_PROPAGATION");
console.log("CYCLIC_STABILITY:PASS rho=" + res.effectiveRho + " gamma=" + res.gammaUsed);
"""
    proc = subprocess.run(
        ["node", "--experimental-strip-types", "--input-type=module", "-e", js_driver],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "CYCLIC_STABILITY:PASS" in proc.stdout


def test_shock_simulator_real_atlas_hormuz_and_tsmc() -> None:
    atlas_json = ATLAS_WEB.read_text(encoding="utf-8")
    assert len(json.loads(atlas_json)["rois"]) >= 320
    js_driver = f"""
import fs from "node:fs";
import {{ simulateAtlasShock }} from "file://{WHATIF_TS}";

const atlas = JSON.parse(fs.readFileSync("{ATLAS_WEB}", "utf8"));
const r1 = simulateAtlasShock(atlas, "roi_hormuz", -0.7, {{ channel: "supply_volume", maxHops: 4 }});
const r2 = simulateAtlasShock(atlas, "roi_tsmc_tainan", -0.5, {{ channel: "supply_volume", maxHops: 4 }});

if (!r1.converged || r1.effectiveRho > 0.90) throw new Error("HORMUZ_UNSTABLE:" + r1.effectiveRho);
if (r1.totalAffectedCount < 5) throw new Error("HORMUZ_LOW_IMPACT:" + r1.totalAffectedCount);
if (!r2.converged || r2.effectiveRho > 0.90) throw new Error("TSMC_UNSTABLE:" + r2.effectiveRho);
if (r2.totalAffectedCount < 5) throw new Error("TSMC_LOW_IMPACT:" + r2.totalAffectedCount);
console.log("REAL_ATLAS_SHOCK:PASS hormuz=" + r1.totalAffectedCount + " (rho=" + r1.effectiveRho + ") tsmc=" + r2.totalAffectedCount + " (rho=" + r2.effectiveRho + ")");
"""
    proc = subprocess.run(
        ["node", "--experimental-strip-types", "--input-type=module", "-e", js_driver],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "REAL_ATLAS_SHOCK:PASS" in proc.stdout
