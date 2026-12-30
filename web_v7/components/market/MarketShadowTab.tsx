"use client";

import { formatUtcShort } from "@/lib/data_client";
import type { MarketShadowPayload } from "@/lib/types";

export interface MarketShadowTabProps {
  market: MarketShadowPayload | null;
}

const DISCLAIMER_TEXT =
  "Read-only contextual ledger — Neton v7 is an orbital and multi-source intelligence network, not a trading execution engine.";

function ratioPositionPct(ratio: number): number {
  const clamped = Math.max(0.4, Math.min(2.2, ratio));
  return ((clamped - 0.4) / (2.2 - 0.4)) * 100;
}

function regimeTextClass(label: string): string {
  const upper = label.toUpperCase();
  if (upper.includes("HIGH") || upper.includes("STRESS") || upper.includes("CRISIS") || upper.includes("DEF")) {
    return "text-crit";
  }
  if (upper.includes("ELEV") || upper.includes("CAUT") || upper.includes("MOD")) {
    return "text-warn";
  }
  if (upper.includes("CALM") || upper.includes("LOW") || upper.includes("NORM")) {
    return "text-ok";
  }
  return "text-inkMuted";
}

function fmtNum(v: number | null, digits = 2, suffix = ""): string {
  if (v === null || Number.isNaN(v)) return "—";
  return `${v.toFixed(digits)}${suffix}`;
}

export function MarketShadowTab({ market }: MarketShadowTabProps) {
  const ratio = market?.aci_vol_ratio_latest ?? null;
  const sourceEntries = market ? Object.entries(market.sources) : [];

  return (
    <div className="flex h-full w-full flex-col overflow-y-auto bg-canvas px-6 py-6 text-ink">
      <div className="mx-auto w-full max-w-5xl space-y-8">
        {/* Discreet Left-Rule Disclaimer */}
        <header className="border-b border-rule pb-4">
          <h1 className="text-[20px] font-medium tracking-[-0.015em] text-ink">
            Market shadow ledger
          </h1>
          <div className="mt-3 border-l-2 border-warn pl-3 text-[12px] leading-relaxed text-inkMuted">
            <span className="font-medium text-warn">EOD delayed · read-only.</span>{" "}
            {market?.disclaimer || DISCLAIMER_TEXT}
          </div>
          <p className="mt-2 font-mono text-[10px] tabular-nums text-inkDim">
            Updated {formatUtcShort(market?.generated_at_utc)}
          </p>
        </header>

        {!market ? (
          <p className="py-6 text-[12px] text-inkDim">
            market_shadow.json unavailable in active bundle.
          </p>
        ) : (
          <>
            {/* Engine D ACI Volatility Scale */}
            <section className="border-b border-rule pb-6">
              <div className="flex items-baseline justify-between gap-2">
                <h2 className="text-[13px] font-medium text-ink">
                  Engine D · ACI volatility ratio
                </h2>
                <span className={`font-mono text-[11px] ${regimeTextClass(market.aci_regime_label)}`}>
                  {market.aci_regime_label || "Unknown"}
                </span>
              </div>

              <div className="mt-4 flex flex-col gap-4 sm:flex-row sm:items-center sm:gap-8">
                <div className="shrink-0 font-mono text-[26px] font-medium tabular-nums text-ink">
                  {ratio !== null ? `${ratio.toFixed(3)}×` : "—"}
                </div>

                <div className="flex-1">
                  <div className="relative h-2.5 w-full bg-elevated">
                    <div className="absolute inset-y-0 left-0 w-[33.3%] bg-ok/25" />
                    <div className="absolute inset-y-0 left-[33.3%] w-[33.3%] bg-warn/25" />
                    <div className="absolute inset-y-0 left-[66.6%] right-0 bg-crit/25" />
                    <div
                      className="absolute inset-y-0 w-px bg-ink/50"
                      style={{ left: `${ratioPositionPct(1.0)}%` }}
                    />
                    {ratio !== null && (
                      <div
                        className="absolute -inset-y-1 w-[2px] -translate-x-1/2 bg-ink"
                        style={{ left: `${ratioPositionPct(ratio)}%` }}
                        title={`aci_vol_ratio_latest: ${ratio.toFixed(3)}×`}
                      />
                    )}
                  </div>
                  <div className="mt-2 flex justify-between font-mono text-[10px] tabular-nums text-inkDim">
                    <span>0.40× calm</span>
                    <span>1.00× nominal</span>
                    <span>1.60× elevated</span>
                    <span>2.20×+ stress</span>
                  </div>
                </div>
              </div>
            </section>

            {/* Comparison Table */}
            <section>
              <div className="mb-3 flex items-baseline justify-between">
                <h2 className="text-[13px] font-medium text-ink">
                  Passive contextual comparison
                </h2>
                <span className="font-mono text-[10px] tabular-nums text-inkDim">
                  {market.strategies.length} series
                </span>
              </div>

              {market.strategies.length === 0 ? (
                <p className="border-t border-rule py-6 text-[12px] text-inkDim">
                  No shadow series recorded.
                </p>
              ) : (
                <div className="overflow-x-auto border-t border-rule">
                  <table className="w-full border-collapse text-left">
                    <thead>
                      <tr className="border-b border-rule text-[11px] text-inkDim">
                        <th className="py-2 pr-3 font-normal">Series</th>
                        <th className="py-2 px-3 font-normal">Commit</th>
                        <th className="py-2 px-3 font-normal">Window</th>
                        <th className="py-2 px-3 text-right font-normal">Sharpe (net)</th>
                        <th className="py-2 px-3 text-right font-normal">Sortino (net)</th>
                        <th className="py-2 px-3 text-right font-normal">Max DD</th>
                        <th className="py-2 px-3 text-right font-normal">Ann. return</th>
                        <th className="py-2 pl-3 font-normal">Note</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-ruleSubtle">
                      {market.strategies.map((st) => (
                        <tr key={st.strategy_id} className="hover:bg-elevated/40">
                          <td className="py-2.5 pr-3">
                            <div className="text-[12px] font-medium text-ink">{st.label}</div>
                            <div className="font-mono text-[10px] text-inkDim">
                              {st.strategy_id}
                            </div>
                          </td>
                          <td
                            className="whitespace-nowrap py-2.5 px-3 font-mono text-[11px] text-accent"
                            title={st.source_commit}
                          >
                            {st.source_commit ? st.source_commit.slice(0, 10) : "—"}
                          </td>
                          <td className="whitespace-nowrap py-2.5 px-3 font-mono text-[11px] tabular-nums text-inkMuted">
                            {st.window || "—"}
                          </td>
                          <td className="whitespace-nowrap py-2.5 px-3 text-right font-mono text-[11px] tabular-nums text-ink">
                            {fmtNum(st.sharpe_net, 2)}
                          </td>
                          <td className="whitespace-nowrap py-2.5 px-3 text-right font-mono text-[11px] tabular-nums text-ink">
                            {fmtNum(st.sortino_net, 2)}
                          </td>
                          <td
                            className={`whitespace-nowrap py-2.5 px-3 text-right font-mono text-[11px] tabular-nums ${
                              st.max_dd_pct === null ? "text-inkDim" : "text-crit"
                            }`}
                          >
                            {fmtNum(st.max_dd_pct, 2, "%")}
                          </td>
                          <td
                            className={`whitespace-nowrap py-2.5 px-3 text-right font-mono text-[11px] tabular-nums ${
                              st.ann_return_pct === null
                                ? "text-inkDim"
                                : st.ann_return_pct >= 0
                                  ? "text-ok"
                                  : "text-crit"
                            }`}
                          >
                            {st.ann_return_pct !== null
                              ? `${st.ann_return_pct >= 0 ? "+" : ""}${st.ann_return_pct.toFixed(2)}%`
                              : "—"}
                          </td>
                          <td className="max-w-[260px] py-2.5 pl-3 text-[11px] text-inkMuted">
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
              <section className="border-t border-rule pt-4">
                <h2 className="mb-2 text-[12px] font-medium text-inkMuted">Source provenance</h2>
                <div className="grid grid-cols-1 gap-x-8 divide-y divide-ruleSubtle sm:grid-cols-2">
                  {sourceEntries.map(([key, val]) => (
                    <div
                      key={key}
                      className="flex items-center justify-between gap-4 py-1.5 font-mono text-[11px]"
                    >
                      <span className="truncate text-ink">{key}</span>
                      <span className="truncate text-inkDim" title={val}>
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
