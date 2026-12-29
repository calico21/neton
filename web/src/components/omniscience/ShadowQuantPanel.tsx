import { BarChart3 } from "lucide-react";
import type { V4QuantAblationResponse, V4ShadowLedgerResponse } from "../../api/v4";

interface ShadowQuantPanelProps {
  ablation: V4QuantAblationResponse | null;
  shadow: V4ShadowLedgerResponse | null;
}

function fmt(val: number | null | undefined, digits = 3): string {
  if (val === null || val === undefined || Number.isNaN(val)) return "—";
  return val.toFixed(digits);
}

export function ShadowQuantPanel({ ablation, shadow }: ShadowQuantPanelProps) {
  const arms = ablation?.ablation?.arms ?? [];
  const continuity = ablation?.ablation?.benchmark_2026_continuity ?? [];
  const books = shadow?.report?.books ?? {};
  const reliability = shadow?.source_reliability_history ?? [];

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 10,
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
          <BarChart3 size={12} color="var(--text-primary)" />
          <span className="mono" style={{ fontSize: 10, letterSpacing: "0.06em" }}>
            QUANT ABLATION · DSR · SHADOW LEDGER
          </span>
        </div>
        {ablation?.ablation && (
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            N={ablation.ablation.n_episodes} ep · {ablation.ablation.cv.n_splits}-fold purge=
            {ablation.ablation.cv.purge_days}d
          </span>
        )}
      </div>

      {/* 4-Arm Ablation Scorecard */}
      <div>
        <div className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)", marginBottom: 4 }}>
          4-ARM PURGED &amp; EMBARGOED WALK-FORWARD CV
        </div>
        <div style={{ overflowX: "auto" }}>
          <table
            className="mono"
            style={{ width: "100%", borderCollapse: "collapse", fontSize: 9.5 }}
          >
            <thead>
              <tr style={{ borderBottom: "1px solid var(--border-default)", color: "var(--text-muted)" }}>
                <th style={{ textAlign: "left", padding: "3px 4px" }}>ARM</th>
                <th style={{ textAlign: "right", padding: "3px 4px" }}>AUC</th>
                <th style={{ textAlign: "right", padding: "3px 4px" }}>PR</th>
                <th style={{ textAlign: "right", padding: "3px 4px" }}>BSS</th>
                <th style={{ textAlign: "right", padding: "3px 4px" }}>SHARPE</th>
                <th style={{ textAlign: "right", padding: "3px 4px" }}>PSR</th>
                <th style={{ textAlign: "right", padding: "3px 4px" }}>DSR</th>
                <th style={{ textAlign: "right", padding: "3px 4px" }}>STATUS</th>
              </tr>
            </thead>
            <tbody>
              {arms.map((arm) => {
                const statusColor =
                  arm.status === "PROMOTED_DEFAULT"
                    ? "#4ade80"
                    : arm.status === "REJECTED_BY_ABLATION"
                      ? "var(--sig-critical-soft)"
                      : "var(--text-muted)";
                return (
                  <tr key={arm.experiment_id} style={{ borderBottom: "1px solid var(--border-subtle)" }}>
                    <td style={{ padding: "4px", color: "var(--text-primary)" }}>{arm.arm_name}</td>
                    <td style={{ padding: "4px", textAlign: "right" }}>{fmt(arm.metrics.roc_auc)}</td>
                    <td style={{ padding: "4px", textAlign: "right" }}>{fmt(arm.metrics.pr_auc)}</td>
                    <td style={{ padding: "4px", textAlign: "right" }}>{fmt(arm.metrics.bss)}</td>
                    <td style={{ padding: "4px", textAlign: "right" }}>
                      {fmt(arm.metrics.net_sharpe)}
                    </td>
                    <td style={{ padding: "4px", textAlign: "right" }}>{fmt(arm.metrics.psr)}</td>
                    <td style={{ padding: "4px", textAlign: "right" }}>{fmt(arm.metrics.dsr)}</td>
                    <td style={{ padding: "4px", textAlign: "right", color: statusColor }}>
                      {arm.status}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>

      {/* 3 Deduplicated Shadow Books */}
      <div>
        <div className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)", marginBottom: 4 }}>
          SHADOW PAPER LEDGER (READ-ONLY · ZERO EXECUTION)
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: 6 }}>
          {(["FADE_BLUFF", "BUILDUP_LONG", "SUPPLY_SHOCK_SPREAD"] as const).map((bk) => {
            const info = books[bk];
            return (
              <div
                key={bk}
                style={{
                  padding: 6,
                  borderRadius: 4,
                  border: "1px solid var(--border-subtle)",
                  background: "rgba(8,10,14,0.45)",
                }}
              >
                <div className="mono" style={{ fontSize: 9, color: "var(--text-primary)" }}>
                  {bk}
                </div>
                <div className="mono" style={{ fontSize: 10, color: "var(--text-secondary)", marginTop: 2 }}>
                  trades={info?.n_trades ?? 0} · open={info?.n_pending_open ?? 0} · res=
                  {info?.n_resolved ?? 0}
                </div>
                <div className="mono" style={{ fontSize: 8.5, color: "var(--sig-amber-soft)", marginTop: 2 }}>
                  {info?.sample_status ?? "NO_DATA"}
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* 14-case 2026 Continuity Benchmark vs v3.2 */}
      {continuity.length > 0 && (
        <div>
          <div className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)", marginBottom: 4 }}>
            14-CASE 2026 CONTINUITY VS v3.2
          </div>
          <table
            className="mono"
            style={{ width: "100%", borderCollapse: "collapse", fontSize: 9 }}
          >
            <thead>
              <tr style={{ borderBottom: "1px solid var(--border-default)", color: "var(--text-muted)" }}>
                <th style={{ textAlign: "left", padding: "2px 4px" }}>MODEL</th>
                <th style={{ textAlign: "right", padding: "2px 4px" }}>AUC</th>
                <th style={{ textAlign: "right", padding: "2px 4px" }}>BRIER</th>
                <th style={{ textAlign: "right", padding: "2px 4px" }}>BSS</th>
              </tr>
            </thead>
            <tbody>
              {continuity.map((c) => (
                <tr key={c.arm} style={{ borderBottom: "1px solid var(--border-subtle)" }}>
                  <td style={{ padding: "3px 4px", color: c.arm.startsWith("v4::") ? "var(--text-primary)" : "var(--text-muted)" }}>
                    {c.arm}
                  </td>
                  <td style={{ padding: "3px 4px", textAlign: "right" }}>{fmt(c.roc_auc)}</td>
                  <td style={{ padding: "3px 4px", textAlign: "right" }}>{fmt(c.brier_score)}</td>
                  <td style={{ padding: "3px 4px", textAlign: "right" }}>{fmt(c.bss_050)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* Source Reliability R_s */}
      <div>
        <div className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)", marginBottom: 3 }}>
          CLOSED-LOOP SOURCE RELIABILITY (R_s)
        </div>
        {reliability.length === 0 ? (
          <div className="mono" style={{ fontSize: 9, color: "var(--text-muted)" }}>
            Awaiting ≥30 resolved live episodes before updating R_s weights (gate ≤ 0.50 → 0.0).
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
            {reliability.slice(0, 6).map((r) => (
              <div
                key={r.record_id}
                className="mono"
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  fontSize: 9,
                  color: "var(--text-secondary)",
                }}
              >
                <span>{r.source_id}</span>
                <span>
                  R_s={r.reliability_r_s.toFixed(3)} (n={r.n_resolved})
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
