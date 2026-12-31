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
  { id: "supply_volume", label: "Supply Volume" },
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
    <aside className="absolute right-3 top-12 z-30 flex max-h-[calc(100%-64px)] w-[350px] flex-col border border-rule bg-surface/95 text-ink backdrop-blur-sm">
      <header className="flex items-center justify-between border-b border-rule px-3.5 py-2.5">
        <div className="flex items-center gap-2">
          <Zap className="h-3.5 w-3.5 text-crit" strokeWidth={1.6} />
          <span className="text-[12px] font-medium">What-If Shock Simulator</span>
          <span className="font-mono text-[9.5px] text-inkDim">W</span>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close Shock Simulator"
          className="text-inkDim hover:text-ink"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.5} />
        </button>
      </header>

      <div className="flex-1 overflow-y-auto px-3.5 py-3 space-y-3">
        {/* Epicenter selector */}
        <div>
          <label className="mb-1 block font-mono text-[10px] uppercase tracking-wider text-inkDim">
            Shock Epicenter
          </label>
          <input
            type="text"
            value={filterQuery}
            onChange={(e) => setFilterQuery(e.target.value)}
            placeholder="Filter 337 ROIs (Hormuz, TSMC, Suez…)"
            className="mb-1.5 w-full border border-rule bg-canvas px-2 py-1 text-[11px] text-ink placeholder:text-inkDim focus:border-accent focus:outline-none"
          />
          <select
            value={activeId}
            onChange={(e) => setSelectedRoiId(e.target.value)}
            className="w-full border border-rule bg-canvas px-2 py-1.5 text-[11px] text-ink focus:border-accent focus:outline-none"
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
          <div className="mb-1 font-mono text-[10px] uppercase tracking-wider text-inkDim">
            Shock Channel
          </div>
          <div className="grid grid-cols-3 gap-1">
            {SHOCK_CHANNELS.map((c) => (
              <button
                key={c.id}
                type="button"
                onClick={() => setChannel(c.id)}
                className={`border px-2 py-1 text-[10.5px] transition-colors ${
                  channel === c.id
                    ? "border-accent bg-accent/15 text-ink"
                    : "border-rule bg-canvas text-inkDim hover:text-inkMuted"
                }`}
              >
                {c.label}
              </button>
            ))}
          </div>
        </div>

        {/* Severity slider */}
        <div>
          <div className="mb-1 flex items-center justify-between font-mono text-[10px]">
            <span className="uppercase tracking-wider text-inkDim">Disruption Severity</span>
            <span className="text-crit tabular-nums">−{severityPct}%</span>
          </div>
          <input
            type="range"
            min={10}
            max={100}
            step={5}
            value={severityPct}
            onChange={(e) => setSeverityPct(Number(e.target.value))}
            className="w-full accent-[#E06C75]"
          />
        </div>

        {/* Run / Reset buttons */}
        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={!atlas || !activeId}
            onClick={() => onRunShock(activeId, -severityPct / 100, channel)}
            className="flex flex-1 items-center justify-center gap-1.5 bg-crit/90 px-3 py-1.5 text-[11px] font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-40"
          >
            <Zap className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span>Run Leontief Shock</span>
          </button>
          {shockResult && (
            <button
              type="button"
              onClick={onResetShock}
              className="flex items-center gap-1 border border-rule bg-canvas px-2.5 py-1.5 text-[11px] text-inkMuted hover:text-ink"
              title="Reset Scenario"
            >
              <RotateCcw className="h-3 w-3" strokeWidth={1.5} />
              <span>Reset</span>
            </button>
          )}
        </div>

        {/* Results */}
        {shockResult && (
          <div className="border-t border-rule pt-3 space-y-3">
            <div className="grid grid-cols-2 gap-2 font-mono text-[10px]">
              <div className="border border-rule bg-canvas px-2 py-1.5">
                <div className="text-inkDim">Affected ROIs</div>
                <div className="text-[13px] text-ink tabular-nums">
                  {shockResult.totalAffectedCount}
                </div>
              </div>
              <div className="border border-rule bg-canvas px-2 py-1.5">
                <div className="text-inkDim">Effective ρ</div>
                <div className="text-[13px] text-ok tabular-nums">
                  {shockResult.effectiveRho.toFixed(3)}{" "}
                  <span className="text-[9px] text-inkDim">≤0.90</span>
                </div>
              </div>
              <div className="border border-rule bg-canvas px-2 py-1.5">
                <div className="text-inkDim">Avg ΔSupply</div>
                <div className="text-[13px] text-crit tabular-nums">
                  {shockResult.avgDeltaSupplyPct}%
                </div>
              </div>
              <div className="border border-rule bg-canvas px-2 py-1.5">
                <div className="text-inkDim">Avg ΔCost Idx</div>
                <div className="text-[13px] text-warn tabular-nums">
                  +{shockResult.avgDeltaCostIndex}
                </div>
              </div>
            </div>

            {shockResult.exposedTickers.length > 0 && (
              <div>
                <div className="mb-1 font-mono text-[10px] uppercase tracking-wider text-inkDim">
                  Exposed Tickers
                </div>
                <div className="flex flex-wrap gap-1">
                  {shockResult.exposedTickers.slice(0, 10).map((t) => (
                    <span
                      key={t.ticker}
                      className="border border-rule bg-canvas px-1.5 py-0.5 font-mono text-[9.5px] text-inkMuted"
                    >
                      {t.ticker}{" "}
                      <span className="text-warn">{t.exposure.toFixed(2)}</span>
                    </span>
                  ))}
                </div>
              </div>
            )}

            <div>
              <div className="mb-1 font-mono text-[10px] uppercase tracking-wider text-inkDim">
                Propagation Ranking (ephemeral branch)
              </div>
              <div className="max-h-[190px] divide-y divide-ruleSubtle overflow-y-auto border border-rule bg-canvas">
                {shockResult.affectedRois.slice(0, 16).map((hit) => (
                  <button
                    key={hit.roiId}
                    type="button"
                    onClick={() => onJumpToRoi(hit.roiId)}
                    className="flex w-full items-center justify-between gap-2 px-2 py-1.5 text-left hover:bg-elevated"
                  >
                    <div className="min-w-0">
                      <div className="truncate text-[11px] text-ink">{hit.name}</div>
                      <div className="font-mono text-[9px] text-inkDim">
                        Hop {hit.hop} · {hit.category}
                      </div>
                    </div>
                    <span
                      className={`shrink-0 font-mono text-[10.5px] tabular-nums ${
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
