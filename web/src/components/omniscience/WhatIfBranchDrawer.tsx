import { AlertTriangle, Play, SlidersHorizontal } from "lucide-react";
import type { V4WhatIfResponse } from "../../api/v4";

const BUILTIN_SCENARIO_BTNS = [
  { id: "hormuz_disruption_14d", label: "Hormuz 14d" },
  { id: "taiwan_blockade_30d", label: "Taiwan Blockade 30d" },
  { id: "red_sea_cable_reroute", label: "Red Sea Reroute" },
  { id: "euv_hbm_export_control", label: "EUV/HBM Export Ctrl" },
] as const;

interface WhatIfBranchDrawerProps {
  selectedNodeId: string | null;
  shockMagnitude: number;
  onShockMagnitudeChange: (val: number) => void;
  dampingGamma: number;
  onDampingGammaChange: (val: number) => void;
  loading: boolean;
  error: string | null;
  result: V4WhatIfResponse | null;
  onRunScenario: (scenarioId: string) => void;
  onRunCustomShock: () => void;
}

export function WhatIfBranchDrawer({
  selectedNodeId,
  shockMagnitude,
  onShockMagnitudeChange,
  dampingGamma,
  onDampingGammaChange,
  loading,
  error,
  result,
  onRunScenario,
  onRunCustomShock,
}: WhatIfBranchDrawerProps) {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 8,
        padding: 10,
        background: "var(--bg-panel-glass)",
        border: "1px solid var(--border-default)",
        borderRadius: 6,
        overflowY: "auto",
        height: "100%",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          <SlidersHorizontal size={12} color="var(--sig-amber-soft)" />
          <span
            className="mono"
            style={{ fontSize: 10, letterSpacing: "0.06em", color: "var(--text-primary)" }}
          >
            WHAT-IF COUNTERFACTUAL BRANCH
          </span>
        </div>
        <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
          persist=false (read-only)
        </span>
      </div>

      {/* Built-in Scenario buttons */}
      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 4 }}>
        {BUILTIN_SCENARIO_BTNS.map((s) => {
          const active = result?.scenario_id === s.id;
          return (
            <button
              key={s.id}
              type="button"
              disabled={loading}
              onClick={() => onRunScenario(s.id)}
              className="mono"
              style={{
                padding: "5px 6px",
                fontSize: 9.5,
                borderRadius: 4,
                border: `1px solid ${active ? "var(--sig-amber-soft)" : "var(--border-default)"}`,
                background: active ? "var(--sig-amber-bg)" : "var(--bg-hover)",
                color: active ? "var(--sig-amber-soft)" : "var(--text-secondary)",
                textAlign: "left",
              }}
            >
              {s.label}
            </button>
          );
        })}
      </div>

      {/* Custom Node Shock Controls */}
      <div
        style={{
          padding: 8,
          borderRadius: 4,
          border: "1px solid var(--border-subtle)",
          background: "rgba(8,10,14,0.55)",
          display: "flex",
          flexDirection: "column",
          gap: 6,
        }}
      >
        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10 }}>
          <span className="mono" style={{ color: "var(--text-muted)" }}>
            CUSTOM NODE
          </span>
          <span className="mono" style={{ color: "var(--text-primary)" }}>
            {selectedNodeId ?? "click node in graph/map"}
          </span>
        </div>
        <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 10 }}>
          <span className="mono" style={{ color: "var(--text-muted)", width: 64 }}>
            SHOCK {shockMagnitude.toFixed(2)}
          </span>
          <input
            type="range"
            min={0.1}
            max={1.5}
            step={0.05}
            value={shockMagnitude}
            onChange={(e) => onShockMagnitudeChange(Number(e.target.value))}
            style={{ flex: 1 }}
          />
        </label>
        <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 10 }}>
          <span className="mono" style={{ color: "var(--text-muted)", width: 64 }}>
            γ {dampingGamma.toFixed(2)}
          </span>
          <input
            type="range"
            min={0.1}
            max={1.5}
            step={0.05}
            value={dampingGamma}
            onChange={(e) => onDampingGammaChange(Number(e.target.value))}
            style={{ flex: 1 }}
          />
        </label>
        <button
          type="button"
          disabled={loading || !selectedNodeId}
          onClick={onRunCustomShock}
          className="mono"
          style={{
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            gap: 5,
            padding: "5px 8px",
            fontSize: 10,
            borderRadius: 4,
            border: "1px solid var(--border-strong)",
            background: selectedNodeId ? "var(--bg-active)" : "transparent",
            color: selectedNodeId ? "var(--text-primary)" : "var(--text-faint)",
          }}
        >
          <Play size={10} />
          {loading ? "SOLVING NEUMANN…" : "SIMULATE NODE SHOCK"}
        </button>
      </div>

      {error && (
        <div
          className="mono"
          style={{
            padding: 6,
            fontSize: 10,
            borderRadius: 4,
            border: "1px solid var(--border-critical)",
            background: "var(--sig-critical-bg)",
            color: "var(--sig-critical-soft)",
          }}
        >
          {error}
        </div>
      )}

      {result && (
        <>
          {/* Spectral Stability Strip */}
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(3, 1fr)",
              gap: 4,
            }}
          >
            <div
              style={{
                padding: "5px 6px",
                borderRadius: 4,
                border: "1px solid var(--border-subtle)",
                background: "rgba(8,10,14,0.45)",
              }}
            >
              <div className="mono" style={{ fontSize: 9, color: "var(--text-muted)" }}>
                ρ_raw
              </div>
              <div className="mono" style={{ fontSize: 12, color: "var(--text-primary)" }}>
                {result.rho_raw.toFixed(4)}
              </div>
            </div>
            <div
              style={{
                padding: "5px 6px",
                borderRadius: 4,
                border: "1px solid var(--border-subtle)",
                background: "rgba(8,10,14,0.45)",
              }}
            >
              <div className="mono" style={{ fontSize: 9, color: "var(--text-muted)" }}>
                ρ_eff (γ={result.gamma_effective.toFixed(2)})
              </div>
              <div className="mono" style={{ fontSize: 12, color: "var(--text-primary)" }}>
                {result.rho_effective.toFixed(4)}
              </div>
            </div>
            <div
              style={{
                padding: "5px 6px",
                borderRadius: 4,
                border: `1px solid ${result.spectral_clamped ? "var(--sig-amber-soft)" : "var(--border-subtle)"}`,
                background: result.spectral_clamped
                  ? "var(--sig-amber-bg)"
                  : "rgba(8,10,14,0.45)",
              }}
            >
              <div className="mono" style={{ fontSize: 9, color: "var(--text-muted)" }}>
                STABILITY
              </div>
              <div
                className="mono"
                style={{
                  fontSize: 10.5,
                  color: result.spectral_clamped ? "var(--sig-amber-soft)" : "#4ade80",
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 3,
                }}
              >
                {result.spectral_clamped && <AlertTriangle size={10} />}
                {result.spectral_clamped ? "CLAMPED" : result.converged ? "CONVERGED" : "ITER"}
              </div>
            </div>
          </div>

          {/* Top delta_x ripples */}
          <div>
            <div
              className="mono"
              style={{ fontSize: 9.5, color: "var(--text-muted)", marginBottom: 4 }}
            >
              TOP Δx RIPPLES ({result.top_deltas.length})
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
              {result.top_deltas.slice(0, 8).map((d) => {
                const mag = Math.min(100, Math.abs(d.delta_x) * 90);
                return (
                  <div
                    key={d.entity_id}
                    className="mono"
                    style={{
                      display: "grid",
                      gridTemplateColumns: "1fr 56px",
                      alignItems: "center",
                      gap: 6,
                      fontSize: 9.5,
                    }}
                  >
                    <div style={{ overflow: "hidden" }}>
                      <div
                        style={{
                          whiteSpace: "nowrap",
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          color: "var(--text-secondary)",
                        }}
                      >
                        {d.entity_id}
                      </div>
                      <div
                        style={{
                          height: 3,
                          background: "rgba(255,255,255,0.06)",
                          borderRadius: 2,
                          marginTop: 2,
                        }}
                      >
                        <div
                          style={{
                            width: `${mag}%`,
                            height: "100%",
                            borderRadius: 2,
                            background:
                              d.delta_x >= 0 ? "var(--sig-critical-soft)" : "#7fa8d8",
                          }}
                        />
                      </div>
                    </div>
                    <span
                      style={{
                        textAlign: "right",
                        color:
                          d.delta_x >= 0 ? "var(--sig-critical-soft)" : "#93b7e8",
                      }}
                    >
                      {d.delta_x >= 0 ? "+" : ""}
                      {d.delta_x.toFixed(3)}
                    </span>
                  </div>
                );
              })}
            </div>
          </div>

          {/* Hop-by-hop causal provenance paths */}
          {result.top_causal_paths.length > 0 && (
            <div>
              <div
                className="mono"
                style={{ fontSize: 9.5, color: "var(--text-muted)", marginBottom: 4 }}
              >
                TOP CAUSAL PROVENANCE PATHS
              </div>
              <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                {result.top_causal_paths.slice(0, 4).map((p, i) => (
                  <div
                    key={`${p.source_entity_id}-${p.target_entity_id}-${i}`}
                    className="mono"
                    style={{
                      padding: "4px 6px",
                      borderRadius: 4,
                      border: "1px solid var(--border-subtle)",
                      background: "rgba(8,10,14,0.45)",
                      fontSize: 9,
                      color: "var(--text-secondary)",
                    }}
                  >
                    <div
                      style={{
                        display: "flex",
                        justifyContent: "space-between",
                        color: "var(--text-primary)",
                        marginBottom: 2,
                      }}
                    >
                      <span>
                        {p.source_entity_id} → {p.target_entity_id}
                      </span>
                      <span style={{ color: "var(--sig-amber-soft)" }}>
                        +{p.total_contribution.toFixed(4)}
                      </span>
                    </div>
                    {p.hops.map((h) => (
                      <div key={h.edge_id} style={{ color: "var(--text-muted)" }}>
                        • {h.src} —[{h.channel}]→ {h.dst} (w={h.effective_weight.toFixed(2)})
                      </div>
                    ))}
                  </div>
                ))}
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}
