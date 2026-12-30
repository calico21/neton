"use client";

import { Eye, Gauge, ShieldAlert } from "lucide-react";
import { formatUtcShort } from "@/lib/data_client";
import type { MarketShadowPayload } from "@/lib/types";

export interface MarketShadowTabProps {
  market: MarketShadowPayload | null;
}

const DISCLAIMER_TEXT =
  "READ-ONLY CONTEXTUAL LEDGER — Neton v7 is an orbital & multi-source intelligence network, NOT a trading bot.";

function ratioPositionPct(ratio: number): number {
  // Maps volatility ratio 0.4 .. 2.2 onto 0 .. 100%
  const clamped = Math.max(0.4, Math.min(2.2, ratio));
  return ((clamped - 0.4) / (2.2 - 0.4)) * 100;
}

function regimeBadgeClass(label: string): string {
  const upper = label.toUpperCase();
  if (upper.includes("HIGH") || upper.includes("STRESS") || upper.includes("CRISIS") || upper.includes("DEF")) {
    return "border-signalCrimson/50 bg-signalCrimson/10 text-signalCrimson";
  }
  if (upper.includes("ELEV") || upper.includes("CAUT") || upper.includes("MOD")) {
    return "border-signalAmber/50 bg-signalAmber/10 text-signalAmber";
  }
  if (upper.includes("CALM") || upper.includes("LOW") || upper.includes("NORM")) {
    return "border-signalEmerald/50 bg-signalEmerald/10 text-signalEmerald";
  }
  return "border-hairline bg-panelAlt text-textMuted";
}

function fmtNum(v: number | null, digits = 2, suffix = ""): string {
  if (v === null || Number.isNaN(v)) return "—";
  return `${v.toFixed(digits)}${suffix}`;
}

export function MarketShadowTab({ market }: MarketShadowTabProps) {
  const ratio = market?.aci_vol_ratio_latest ?? null;
  const sourceEntries = market ? Object.entries(market.sources) : [];

  return (
    <div className="flex h-full w-full flex-col overflow-y-auto bg-obsidian p-4 text-[#E5EDF5]">
      <div className="mx-auto w-full max-w-5xl space-y-5">
        {/* Prominent Read-Only Disclaimer Banner */}
        <section className="rounded border border-signalAmber/60 bg-signalAmber/10 px-4 py-3">
          <div className="flex items-start gap-2.5">
            <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-signalAmber" />
            <div>
              <div className="font-mono text-xs font-semibold tracking-wide text-signalAmber">
                {DISCLAIMER_TEXT}
              </div>
              {market?.disclaimer && market.disclaimer !== DISCLAIMER_TEXT && (
                <p className="mt-1 text-[11px] text-signalAmber/90">{market.disclaimer}</p>
              )}
              <div className="mt-1.5 flex flex-wrap items-center gap-2 font-mono text-[10px] text-textMuted">
                <span className="flex items-center gap-1 rounded border border-hairline bg-obsidian/80 px-1.5 py-0.5 text-[#CBD5E1]">
                  <Eye className="h-3 w-3 text-signalCyan" />
                  EOD_DELAYED / READ_ONLY
                </span>
                <span>Updated: {formatUtcShort(market?.generated_at_utc)}</span>
              </div>
            </div>
          </div>
        </section>

        {!market ? (
          <div className="rounded border border-dashed border-hairline bg-panel p-8 text-center font-mono text-xs text-textMuted">
            NO_MARKET_SHADOW_BUNDLE — market_shadow.json unavailable.
          </div>
        ) : (
          <>
            {/* Engine D ACI Volatility Thermometer */}
            <section className="rounded border border-hairline bg-panel p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Gauge className="h-4 w-4 text-signalCyan" />
                  <h2 className="font-mono text-xs font-semibold uppercase tracking-wider text-white">
                    Engine D — ACI Volatility Thermometer
                  </h2>
                </div>
                <span
                  className={`rounded border px-2 py-0.5 font-mono text-[10px] font-semibold uppercase ${regimeBadgeClass(market.aci_regime_label)}`}
                >
                  {market.aci_regime_label || "UNKNOWN"}
                </span>
              </div>

              <div className="mt-4 flex flex-col gap-3 sm:flex-row sm:items-center sm:gap-5">
                <div className="shrink-0 font-mono">
                  <div className="text-[10px] uppercase tracking-wider text-textMuted">
                    aci_vol_ratio_latest
                  </div>
                  <div className="mt-0.5 text-2xl font-semibold text-white">
                    {ratio !== null ? `${ratio.toFixed(3)}×` : "—"}
                  </div>
                </div>

                <div className="flex-1">
                  <div className="relative h-5 w-full overflow-hidden rounded border border-hairline bg-obsidian">
                    {/* Segmented thermometer zones */}
                    <div className="absolute inset-y-0 left-0 w-[33.3%] bg-signalEmerald/25" />
                    <div className="absolute inset-y-0 left-[33.3%] w-[33.3%] bg-signalAmber/25" />
                    <div className="absolute inset-y-0 left-[66.6%] right-0 bg-signalCrimson/25" />

                    {/* 1.0x reference tick */}
                    <div
                      className="absolute inset-y-0 w-px bg-white/40"
                      style={{ left: `${ratioPositionPct(1.0)}%` }}
                      title="1.0× nominal ratio"
                    />

                    {/* Active pointer */}
                    {ratio !== null && (
                      <div
                        className="absolute top-0 bottom-0 w-1 -translate-x-1/2 bg-white shadow-[0_0_8px_rgba(255,255,255,0.85)]"
                        style={{ left: `${ratioPositionPct(ratio)}%` }}
                        title={`aci_vol_ratio_latest: ${ratio.toFixed(3)}×`}
                      />
                    )}
                  </div>
                  <div className="mt-1 flex justify-between font-mono text-[9px] text-textMuted">
                    <span>0.40× CALM</span>
                    <span>1.00× NOMINAL</span>
                    <span>1.60× ELEVATED</span>
                    <span>2.20×+ STRESS</span>
                  </div>
                </div>
              </div>
            </section>

            {/* Passive Strategy / Benchmark Comparison Table */}
            <section>
              <div className="mb-2 flex items-center justify-between">
                <h2 className="font-mono text-xs font-semibold uppercase tracking-wider text-[#CBD5E1]">
                  Passive Contextual Ledger (v6.1 vs v6.0 T4 vs v6.2 T6 vs Benchmarks)
                </h2>
                <span className="font-mono text-[10px] text-textMuted">
                  {market.strategies.length} series
                </span>
              </div>

              {market.strategies.length === 0 ? (
                <div className="rounded border border-dashed border-hairline bg-panel p-6 text-center font-mono text-xs text-textMuted">
                  NO_SHADOW_SERIES_RECORDED
                </div>
              ) : (
                <div className="overflow-x-auto rounded border border-hairline bg-panel">
                  <table className="w-full border-collapse text-left font-mono text-[11px]">
                    <thead className="border-b border-hairline bg-obsidian/80 text-[10px] uppercase tracking-wider text-textMuted">
                      <tr>
                        <th className="px-3 py-2">Series</th>
                        <th className="px-3 py-2">Commit</th>
                        <th className="px-3 py-2">Window</th>
                        <th className="px-3 py-2 text-right">Sharpe (net)</th>
                        <th className="px-3 py-2 text-right">Sortino (net)</th>
                        <th className="px-3 py-2 text-right">Max DD</th>
                        <th className="px-3 py-2 text-right">Ann. Return</th>
                        <th className="px-3 py-2">Note</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-hairline/70">
                      {market.strategies.map((st) => (
                        <tr key={st.strategy_id} className="hover:bg-panelAlt/40">
                          <td className="px-3 py-2">
                            <div className="font-semibold text-white">{st.label}</div>
                            <div className="text-[9px] text-textMuted">{st.strategy_id}</div>
                          </td>
                          <td
                            className="whitespace-nowrap px-3 py-2 text-[10px] text-signalCyan"
                            title={st.source_commit}
                          >
                            {st.source_commit ? st.source_commit.slice(0, 10) : "—"}
                          </td>
                          <td className="whitespace-nowrap px-3 py-2 text-[10px] text-[#CBD5E1]">
                            {st.window || "—"}
                          </td>
                          <td className="whitespace-nowrap px-3 py-2 text-right text-[#E5EDF5]">
                            {fmtNum(st.sharpe_net, 2)}
                          </td>
                          <td className="whitespace-nowrap px-3 py-2 text-right text-[#E5EDF5]">
                            {fmtNum(st.sortino_net, 2)}
                          </td>
                          <td
                            className={`whitespace-nowrap px-3 py-2 text-right ${
                              st.max_dd_pct === null ? "text-textMuted" : "text-signalCrimson"
                            }`}
                          >
                            {fmtNum(st.max_dd_pct, 2, "%")}
                          </td>
                          <td
                            className={`whitespace-nowrap px-3 py-2 text-right ${
                              st.ann_return_pct === null
                                ? "text-textMuted"
                                : st.ann_return_pct >= 0
                                  ? "text-signalEmerald"
                                  : "text-signalCrimson"
                            }`}
                          >
                            {st.ann_return_pct !== null
                              ? `${st.ann_return_pct >= 0 ? "+" : ""}${st.ann_return_pct.toFixed(2)}%`
                              : "—"}
                          </td>
                          <td className="max-w-[260px] px-3 py-2 text-[10px] text-textMuted">
                            {st.note || "—"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            {/* Sources Provenance */}
            {sourceEntries.length > 0 && (
              <section className="rounded border border-hairline bg-panel p-3">
                <div className="mb-2 font-mono text-[10px] uppercase tracking-wider text-textMuted">
                  Read-Only Source Provenance
                </div>
                <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                  {sourceEntries.map(([key, val]) => (
                    <div
                      key={key}
                      className="flex items-center justify-between gap-2 rounded border border-hairline/70 bg-obsidian/70 px-2.5 py-1.5 font-mono text-[10px]"
                    >
                      <span className="truncate text-[#CBD5E1]">{key}</span>
                      <span className="truncate text-textMuted" title={val}>
                        {val}
                      </span>
                    </div>
                  ))}
                </div>
              </section>
            )}
          </>
        )}
      </div>
    </div>
  );
}
