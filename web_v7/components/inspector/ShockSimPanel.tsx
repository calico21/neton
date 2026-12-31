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
      className="neton-glass-popover fixed right-3 top-[80px] z-30 flex max-h-[calc(100vh-164px)] w-[332px] max-w-[calc(100vw-24px)] flex-col overflow-hidden rounded-[16px] text-[#F2F4F7] lg:right-5"
    >
      <header className="flex items-center justify-between border-b border-[rgba(255,255,255,0.08)] px-4 py-3">
        <div className="flex items-center gap-2">
          <Zap className="h-3.5 w-3.5 text-[#D66862]" strokeWidth={1.6} />
          <span className="text-[12.5px] font-semibold text-[#F2F4F7]">What-If Shock Simulator</span>
          <span className="rounded-[4px] border border-[rgba(255,255,255,0.12)] px-1.5 text-[10px] text-[#8E949E]">
            W
          </span>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close Shock Simulator"
          className="flex h-6 w-6 items-center justify-center rounded-full text-[#8E949E] transition-colors hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.6} />
        </button>
      </header>

      <div className="neton-scroller flex-1 space-y-3.5 overflow-y-auto px-4 py-3.5">
        {/* Epicenter selector */}
        <div>
          <label
            htmlFor="shock-filter-input"
            className="mb-1.5 block text-[10.5px] font-medium uppercase tracking-wider text-[#8E949E]"
          >
            Shock Epicenter
          </label>
          <input
            id="shock-filter-input"
            type="text"
            value={filterQuery}
            onChange={(e) => setFilterQuery(e.target.value)}
            placeholder="Filter 337 ROIs (Hormuz, TSMC, Suez…)"
            className="mb-1.5 w-full rounded-[8px] border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] px-3 py-1.5 text-[11.5px] text-[#F2F4F7] placeholder:text-[#5F6670] focus:border-[rgba(255,255,255,0.24)] focus:outline-none"
          />
          <select
            aria-label="Select shock epicenter ROI"
            value={activeId}
            onChange={(e) => setSelectedRoiId(e.target.value)}
            className="w-full rounded-[8px] border border-[rgba(255,255,255,0.08)] bg-[#0A0D10] px-2.5 py-1.5 text-[11.5px] text-[#F2F4F7] focus:border-[rgba(255,255,255,0.24)] focus:outline-none"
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
          <div className="mb-1.5 text-[10.5px] font-medium uppercase tracking-wider text-[#8E949E]">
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
                  className={`h-[30px] rounded-[7px] border px-2 text-[11px] font-medium transition-colors ${
                    active
                      ? "border-[rgba(217,168,91,0.55)] bg-[rgba(217,168,91,0.16)] text-[#E6BE7A]"
                      : "border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] text-[#8E949E] hover:border-[rgba(255,255,255,0.18)] hover:text-[#F2F4F7]"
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
          <div className="mb-1 flex items-center justify-between text-[11px]">
            <label htmlFor="shock-severity-slider" className="uppercase tracking-wider text-[#8E949E]">
              Disruption Severity
            </label>
            <span className="font-semibold tabular-nums text-[#D66862]">−{severityPct}%</span>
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
            className="flex h-[36px] flex-1 items-center justify-center gap-1.5 rounded-[8px] bg-[#FFFFFF] px-3 text-[12px] font-semibold text-[#0B0D0F] transition-colors hover:bg-[#E8EAED] disabled:opacity-40"
          >
            <Zap className="h-3.5 w-3.5 text-[#D66862]" strokeWidth={1.8} />
            <span>Run Leontief Shock</span>
          </button>
          {shockResult && (
            <button
              type="button"
              onClick={onResetShock}
              className="flex h-[36px] items-center gap-1 rounded-[8px] border border-[rgba(255,255,255,0.12)] bg-[rgba(255,255,255,0.03)] px-3 text-[11.5px] text-[#8E949E] transition-colors hover:border-[rgba(255,255,255,0.22)] hover:text-[#F2F4F7]"
              title="Reset Scenario"
            >
              <RotateCcw className="h-3.5 w-3.5" strokeWidth={1.5} />
              <span>Reset</span>
            </button>
          )}
        </div>

        {/* Results */}
        {shockResult && (
          <div className="space-y-3 border-t border-[rgba(255,255,255,0.08)] pt-3.5">
            <div className="grid grid-cols-2 gap-2">
              <div className="neton-kpi-tile px-3 py-2">
                <div className="text-[10.5px] text-[#8E949E]">Affected ROIs</div>
                <div className="text-[15px] font-semibold tabular-nums text-[#F2F4F7]">
                  {shockResult.totalAffectedCount}
                </div>
              </div>
              <div className="neton-kpi-tile px-3 py-2">
                <div className="text-[10.5px] text-[#8E949E]">Effective ρ</div>
                <div className="text-[15px] font-semibold tabular-nums text-[#4CC38A]">
                  {shockResult.effectiveRho.toFixed(3)}{" "}
                  <span className="text-[10px] font-normal text-[#5F6670]">≤0.90</span>
                </div>
              </div>
              <div className="neton-kpi-tile px-3 py-2">
                <div className="text-[10.5px] text-[#8E949E]">Avg ΔSupply</div>
                <div className="text-[15px] font-semibold tabular-nums text-[#D66862]">
                  {shockResult.avgDeltaSupplyPct}%
                </div>
              </div>
              <div className="neton-kpi-tile px-3 py-2">
                <div className="text-[10.5px] text-[#8E949E]">Avg ΔCost Idx</div>
                <div className="text-[15px] font-semibold tabular-nums text-[#D9A85B]">
                  +{shockResult.avgDeltaCostIndex}
                </div>
              </div>
            </div>

            {shockResult.exposedTickers.length > 0 && (
              <div>
                <div className="mb-1.5 text-[10.5px] font-medium uppercase tracking-wider text-[#8E949E]">
                  Exposed Tickers
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {shockResult.exposedTickers.slice(0, 10).map((t) => (
                    <span
                      key={t.ticker}
                      className="rounded-[6px] border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] px-2 py-0.5 font-mono text-[10.5px] text-[#8E949E]"
                    >
                      {t.ticker}{" "}
                      <span className="tabular-nums text-[#D9A85B]">{t.exposure.toFixed(2)}</span>
                    </span>
                  ))}
                </div>
              </div>
            )}

            <div>
              <div className="mb-1.5 text-[10.5px] font-medium uppercase tracking-wider text-[#8E949E]">
                Propagation Ranking (ephemeral)
              </div>
              <div className="neton-scroller max-h-[190px] divide-y divide-[rgba(255,255,255,0.06)] overflow-y-auto rounded-[8px] border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.02)]">
                {shockResult.affectedRois.slice(0, 16).map((hit) => (
                  <button
                    key={hit.roiId}
                    type="button"
                    onClick={() => onJumpToRoi(hit.roiId)}
                    className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left transition-colors hover:bg-[rgba(255,255,255,0.05)]"
                  >
                    <div className="min-w-0">
                      <div className="neton-truncate text-[12px] text-[#F2F4F7]" title={hit.name}>
                        {hit.name}
                      </div>
                      <div className="text-[10.5px] text-[#8E949E]">
                        Hop {hit.hop} • {hit.category}
                      </div>
                    </div>
                    <span
                      className={`shrink-0 text-[11px] font-medium tabular-nums ${
                        Math.abs(hit.deltaSupplyPct) >= 25 ? "text-[#D66862]" : "text-[#D9A85B]"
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
