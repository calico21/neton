"use client";

import { useMemo, useState } from "react";
import { RotateCcw, X, Zap } from "lucide-react";
import type { AtlasChannel, GlobalAtlasPayload } from "@/lib/types";
import type { AtlasShockResult } from "@/lib/whatif_math";

export interface ShockSimPanelProps {
  open: boolean;
  atlas: GlobalAtlasPayload | null;
  shockResult: AtlasShockResult | null;
  defaultRoiId?: string | null;
  onRunShock: (roiId: string, magnitude: number, channel: AtlasChannel) => void;
  onResetShock: () => void;
  onJumpToRoi: (roiId: string) => void;
  onClose: () => void;
}

const SHOCK_CHANNELS: Array<{ id: AtlasChannel; label: string }> = [
  { id: "supply_volume", label: "Supply" },
  { id: "input_cost", label: "Input Cost" },
  { id: "regulatory_access", label: "Regulatory" },
];

export function ShockSimPanel({
  open,
  atlas,
  shockResult,
  defaultRoiId,
  onRunShock,
  onResetShock,
  onJumpToRoi,
  onClose,
}: ShockSimPanelProps) {
  const [selectedRoiId, setSelectedRoiId] = useState<string>(defaultRoiId || "roi_hormuz");
  const [severityPct, setSeverityPct] = useState<number>(60);
  const [channel, setChannel] = useState<AtlasChannel>("supply_volume");
  const [filterQuery, setFilterQuery] = useState<string>("");

  const options = useMemo(() => {
    if (!atlas) return [];
    const q = filterQuery.trim().toLowerCase();
    const sorted = [...atlas.rois].sort((a, b) => {
      if (b.importance !== a.importance) return b.importance - a.importance;
      return a.name.localeCompare(b.name);
    });
    if (!q) return sorted.slice(0, 60);
    return sorted
      .filter(
        (r) =>
          r.name.toLowerCase().includes(q) ||
          r.roi_id.toLowerCase().includes(q) ||
          r.category.toLowerCase().includes(q),
      )
      .slice(0, 40);
  }, [atlas, filterQuery]);

  if (!open) return null;

  const activeId = options.some((o) => o.roi_id === selectedRoiId)
    ? selectedRoiId
    : options[0]?.roi_id ?? selectedRoiId;

  return (
    <aside
      aria-label="What-If Shock Simulator"
      className="neton-panel-contain absolute right-3 top-14 z-30 flex max-h-[calc(100%-7.5rem)] w-[356px] max-w-[calc(100%-1.5rem)] flex-col rounded-[2px] border border-ruleCtrl bg-surface text-ink"
    >
      <header className="flex items-center justify-between border-b border-rule px-3.5 py-2.5">
        <div className="flex items-center gap-2">
          <Zap className="h-3.5 w-3.5 text-crit" strokeWidth={1.6} />
          <span className="text-[12px] font-medium text-ink">What-If Shock Simulator</span>
          <span className="rounded-[2px] border border-rule px-1 font-mono text-[11px] text-inkSubtle">
            W
          </span>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close Shock Simulator"
          className="rounded-[2px] border border-transparent p-0.5 text-inkMuted transition-colors hover:border-ruleCtrl hover:text-ink"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.5} />
        </button>
      </header>

      <div className="neton-scroller neton-scroll-shadows flex-1 space-y-3 overflow-y-auto px-3.5 py-3">
        {/* Epicenter selector */}
        <div>
          <label
            htmlFor="shock-filter-input"
            className="mb-1 block font-mono text-[11px] uppercase tracking-wide text-inkMuted"
          >
            Shock Epicenter
          </label>
          <input
            id="shock-filter-input"
            type="text"
            value={filterQuery}
            onChange={(e) => setFilterQuery(e.target.value)}
            placeholder="Filter 337 ROIs (Hormuz, TSMC, Suez…)"
            className="mb-1.5 w-full rounded-[2px] border border-ruleCtrl bg-canvas px-2.5 py-1.5 text-[11px] text-ink placeholder:text-inkSubtle focus:border-accent focus:outline-none"
          />
          <select
            aria-label="Select shock epicenter ROI"
            value={activeId}
            onChange={(e) => setSelectedRoiId(e.target.value)}
            className="w-full rounded-[2px] border border-ruleCtrl bg-canvas px-2 py-1.5 text-[11px] text-ink focus:border-accent focus:outline-none"
          >
            {options.map((r) => (
              <option key={r.roi_id} value={r.roi_id}>
                {r.name} ({r.category})
              </option>
            ))}
          </select>
        </div>

        {/* Channel */}
        <div>
          <div className="mb-1 font-mono text-[11px] uppercase tracking-wide text-inkMuted">
            Shock Channel
          </div>
          <div role="group" aria-label="Shock channel" className="grid grid-cols-3 gap-1.5">
            {SHOCK_CHANNELS.map((c) => {
              const active = channel === c.id;
              return (
                <button
                  key={c.id}
                  type="button"
                  aria-pressed={active}
                  onClick={() => setChannel(c.id)}
                  className={`min-h-[28px] rounded-[2px] border px-2 py-1 text-[11px] transition-colors ${
                    active
                      ? "border-accent bg-accent/20 text-ink"
                      : "border-ruleCtrl bg-canvas text-inkSecondary hover:border-ruleCtrlHover hover:text-ink"
                  }`}
                >
                  {c.label}
                </button>
              );
            })}
          </div>
        </div>

        {/* Severity slider */}
        <div>
          <div className="mb-1 flex items-center justify-between font-mono text-[11px]">
            <label htmlFor="shock-severity-slider" className="uppercase tracking-wide text-inkMuted">
              Disruption Severity
            </label>
            <span className="tabular-nums text-crit">−{severityPct}%</span>
          </div>
          <input
            id="shock-severity-slider"
            type="range"
            min={10}
            max={100}
            step={5}
            value={severityPct}
            onChange={(e) => setSeverityPct(Number(e.target.value))}
            className="neton-slider w-full"
          />
        </div>

        {/* Run / Reset buttons */}
        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={!atlas || !activeId}
            onClick={() => onRunShock(activeId, -severityPct / 100, channel)}
            className="flex min-h-[32px] flex-1 items-center justify-center gap-1.5 rounded-[2px] bg-crit px-3 py-1.5 text-[11px] font-semibold text-canvas transition-opacity hover:opacity-90 disabled:opacity-40"
          >
            <Zap className="h-3.5 w-3.5" strokeWidth={1.8} />
            <span>Run Leontief Shock</span>
          </button>
          {shockResult && (
            <button
              type="button"
              onClick={onResetShock}
              className="flex min-h-[32px] items-center gap-1 rounded-[2px] border border-ruleCtrl bg-canvas px-2.5 py-1.5 text-[11px] text-inkSecondary transition-colors hover:border-ruleCtrlHover hover:text-ink"
              title="Reset Scenario"
            >
              <RotateCcw className="h-3 w-3" strokeWidth={1.5} />
              <span>Reset</span>
            </button>
          )}
        </div>

        {/* Results */}
        {shockResult && (
          <div className="space-y-3 border-t border-rule pt-3">
            <div className="grid grid-cols-2 gap-2 font-mono text-[11px]">
              <div className="rounded-[2px] border border-rule bg-canvas px-2.5 py-1.5">
                <div className="text-inkSubtle">Affected ROIs</div>
                <div className="text-[13px] tabular-nums text-ink">
                  {shockResult.totalAffectedCount}
                </div>
              </div>
              <div className="rounded-[2px] border border-rule bg-canvas px-2.5 py-1.5">
                <div className="text-inkSubtle">Effective ρ</div>
                <div className="text-[13px] tabular-nums text-ok">
                  {shockResult.effectiveRho.toFixed(3)}{" "}
                  <span className="text-[11px] text-inkSubtle">≤0.90</span>
                </div>
              </div>
              <div className="rounded-[2px] border border-rule bg-canvas px-2.5 py-1.5">
                <div className="text-inkSubtle">Avg ΔSupply</div>
                <div className="text-[13px] tabular-nums text-crit">
                  {shockResult.avgDeltaSupplyPct}%
                </div>
              </div>
              <div className="rounded-[2px] border border-rule bg-canvas px-2.5 py-1.5">
                <div className="text-inkSubtle">Avg ΔCost Idx</div>
                <div className="text-[13px] tabular-nums text-warn">
                  +{shockResult.avgDeltaCostIndex}
                </div>
              </div>
            </div>

            {shockResult.exposedTickers.length > 0 && (
              <div>
                <div className="mb-1.5 font-mono text-[11px] uppercase tracking-wide text-inkMuted">
                  Exposed Tickers
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {shockResult.exposedTickers.slice(0, 10).map((t) => (
                    <span
                      key={t.ticker}
                      className="rounded-[2px] border border-rule bg-canvas px-1.5 py-0.5 font-mono text-[11px] text-inkSecondary"
                    >
                      {t.ticker}{" "}
                      <span className="tabular-nums text-warn">{t.exposure.toFixed(2)}</span>
                    </span>
                  ))}
                </div>
              </div>
            )}

            <div>
              <div className="mb-1.5 font-mono text-[11px] uppercase tracking-wide text-inkMuted">
                Propagation Ranking (ephemeral)
              </div>
              <div className="neton-scroller max-h-[190px] divide-y divide-ruleSubtle overflow-y-auto rounded-[2px] border border-rule bg-canvas">
                {shockResult.affectedRois.slice(0, 16).map((hit) => (
                  <button
                    key={hit.roiId}
                    type="button"
                    onClick={() => onJumpToRoi(hit.roiId)}
                    className="flex w-full items-center justify-between gap-2 px-2.5 py-1.5 text-left transition-colors hover:bg-elevated"
                  >
                    <div className="min-w-0">
                      <div className="neton-truncate text-[12px] text-ink" title={hit.name}>
                        {hit.name}
                      </div>
                      <div className="font-mono text-[11px] text-inkSubtle">
                        Hop {hit.hop} · {hit.category}
                      </div>
                    </div>
                    <span
                      className={`shrink-0 font-mono text-[11px] tabular-nums ${
                        Math.abs(hit.deltaSupplyPct) >= 25 ? "text-crit" : "text-warn"
                      }`}
                    >
                      {hit.deltaSupplyPct > 0 ? "+" : ""}
                      {hit.deltaSupplyPct}%
                    </span>
                  </button>
                ))}
              </div>
            </div>
          </div>
        )}
      </div>
    </aside>
  );
}
