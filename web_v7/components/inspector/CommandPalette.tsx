"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Search } from "lucide-react";
import type { RoiDefinition } from "@/lib/types";

export interface CommandPaletteProps {
  open: boolean;
  rois: RoiDefinition[];
  onSelectRoi: (roiId: string) => void;
  onClose: () => void;
}

export function CommandPalette({
  open,
  rois,
  onSelectRoi,
  onClose,
}: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [activeIdx, setActiveIdx] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (open) {
      setQuery("");
      setActiveIdx(0);
      window.setTimeout(() => inputRef.current?.focus(), 0);
    }
  }, [open]);

  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return rois.slice(0, 12);
    return rois
      .filter((r) => {
        if (r.name.toLowerCase().includes(q)) return true;
        if (r.roi_id.toLowerCase().includes(q)) return true;
        if (r.country.toLowerCase().includes(q)) return true;
        if (r.region.toLowerCase().includes(q)) return true;
        if (r.category.toLowerCase().includes(q)) return true;
        if (r.linked_node_ids.some((id) => id.toLowerCase().includes(q))) return true;
        return false;
      })
      .slice(0, 14);
  }, [rois, query]);

  useEffect(() => {
    setActiveIdx(0);
  }, [query]);

  if (!open) return null;

  const commit = (idx: number) => {
    const chosen = matches[idx];
    if (!chosen) return;
    onSelectRoi(chosen.roi_id);
    onClose();
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-canvas/70 pt-[14vh]"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Jump to ROI or ticker"
        className="w-full max-w-[520px] border border-rule bg-surface text-ink"
      >
        <div className="flex items-center gap-2.5 border-b border-rule px-3.5 py-2.5">
          <Search className="h-3.5 w-3.5 shrink-0 text-inkDim" strokeWidth={1.5} />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                e.preventDefault();
                onClose();
              } else if (e.key === "ArrowDown") {
                e.preventDefault();
                setActiveIdx((i) => Math.min(Math.max(0, matches.length - 1), i + 1));
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setActiveIdx((i) => Math.max(0, i - 1));
              } else if (e.key === "Enter") {
                e.preventDefault();
                commit(activeIdx);
              }
            }}
            placeholder="Jump to ROI, chokepoint, country, or ticker…"
            className="w-full bg-transparent text-[13px] text-ink placeholder:text-inkDim focus:outline-none"
          />
          <span className="shrink-0 font-mono text-[10px] text-inkDim">ESC</span>
        </div>

        <div className="max-h-[340px] divide-y divide-ruleSubtle overflow-y-auto">
          {matches.length === 0 ? (
            <div className="px-4 py-6 text-center text-[12px] text-inkDim">
              No matching ROIs or linked tickers.
            </div>
          ) : (
            matches.map((roi, idx) => {
              const active = idx === activeIdx;
              return (
                <button
                  key={roi.roi_id}
                  type="button"
                  onMouseEnter={() => setActiveIdx(idx)}
                  onClick={() => commit(idx)}
                  className={`flex w-full items-center justify-between gap-3 px-3.5 py-2 text-left transition-colors ${
                    active ? "bg-elevated" : ""
                  }`}
                >
                  <div className="min-w-0">
                    <div className="truncate text-[12px] font-medium text-ink">
                      {roi.name}
                    </div>
                    <div className="mt-0.5 truncate font-mono text-[10px] text-inkDim">
                      {roi.country} · {roi.category.replace("_", " ")}
                      {roi.linked_node_ids.length > 0
                        ? ` · ${roi.linked_node_ids.slice(0, 3).join(", ")}`
                        : ""}
                    </div>
                  </div>
                  <span className="shrink-0 font-mono text-[10px] tabular-nums text-inkMuted">
                    {roi.lat.toFixed(2)}°, {roi.lon.toFixed(2)}°
                  </span>
                </button>
              );
            })
          )}
        </div>

        <div className="flex items-center justify-between border-t border-rule px-3.5 py-1.5 font-mono text-[10px] text-inkDim">
          <span>↑↓ navigate · ↵ jump</span>
          <span>1–5 bands · M 10m · C clouds · S swipe · R reset</span>
        </div>
      </div>
    </div>
  );
}
