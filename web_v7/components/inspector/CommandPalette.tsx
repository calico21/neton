"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Compass, Flame, Globe2, Satellite, Search, Waves } from "lucide-react";
import { CORRIDOR_BOOKMARKS, type CorridorBookmark } from "@/lib/corridors";
import type { AtlasRoi, HazardEvent, SubseaCableFeature, TleRecord } from "@/lib/types";

export interface CommandPaletteProps {
  open: boolean;
  rois: Array<{
    roi_id: string;
    name: string;
    country: string;
    region: string;
    category: string;
    lat: number;
    lon: number;
    linked_node_ids?: string[];
  }>;
  atlasRois?: AtlasRoi[];
  satellites?: TleRecord[];
  hazards?: HazardEvent[];
  subseaCables?: SubseaCableFeature[];
  onSelectRoi: (roiId: string) => void;
  onSelectSatellite?: (noradId: number) => void;
  onSelectHazard?: (hazard: HazardEvent) => void;
  onSelectCorridor?: (corridor: CorridorBookmark) => void;
  onSelectCable?: (cable: SubseaCableFeature) => void;
  onClose: () => void;
}

type PaletteItem =
  | { kind: "roi"; id: string; title: string; meta: string; right: string; payload: string }
  | { kind: "sat"; id: string; title: string; meta: string; right: string; payload: number }
  | { kind: "hazard"; id: string; title: string; meta: string; right: string; payload: HazardEvent }
  | { kind: "corridor"; id: string; title: string; meta: string; right: string; payload: CorridorBookmark }
  | { kind: "cable"; id: string; title: string; meta: string; right: string; payload: SubseaCableFeature };

export function CommandPalette({
  open,
  rois,
  atlasRois = [],
  satellites = [],
  hazards = [],
  subseaCables = [],
  onSelectRoi,
  onSelectSatellite,
  onSelectHazard,
  onSelectCorridor,
  onSelectCable,
  onClose,
}: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [activeIdx, setActiveIdx] = useState(0);
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (open) {
      setQuery("");
      setActiveIdx(0);
      if (!dialog.open) {
        try {
          dialog.showModal();
        } catch {
          // Ignore if already open or unsupported
        }
      }
      window.setTimeout(() => inputRef.current?.focus(), 0);
    } else if (dialog.open) {
      dialog.close();
    }
  }, [open]);

  const matches = useMemo<PaletteItem[]>(() => {
    if (!open) return [];
    const q = query.trim().toLowerCase();
    const out: PaletteItem[] = [];

    for (const c of CORRIDOR_BOOKMARKS) {
      if (!q || c.label.toLowerCase().includes(q) || c.description.toLowerCase().includes(q)) {
        out.push({
          kind: "corridor",
          id: `cor:${c.id}`,
          title: c.label,
          meta: c.description,
          right: "CORRIDOR",
          payload: c,
        });
      }
    }

    const roiPool = atlasRois.length > 0 ? atlasRois : rois;
    let roiHits = 0;
    for (const r of roiPool) {
      if (roiHits >= (q ? 14 : 8)) break;
      const tickers: string[] =
        "linked_tickers" in r && Array.isArray(r.linked_tickers) ? r.linked_tickers : [];
      const tier = "monitoring_tier" in r ? r.monitoring_tier : "ACTIVE_CHIP";
      const nodeIds = r.linked_node_ids ?? [];
      const hit =
        !q ||
        r.name.toLowerCase().includes(q) ||
        r.roi_id.toLowerCase().includes(q) ||
        r.country.toLowerCase().includes(q) ||
        r.region.toLowerCase().includes(q) ||
        r.category.toLowerCase().includes(q) ||
        tickers.some((t) => t.toLowerCase().includes(q)) ||
        nodeIds.some((id) => id.toLowerCase().includes(q));
      if (hit) {
        roiHits += 1;
        out.push({
          kind: "roi",
          id: `roi:${r.roi_id}`,
          title: r.name,
          meta: `${r.country} · ${r.category.replace(/_/g, " ")}${tickers.length ? ` · ${tickers.slice(0, 3).join(", ")}` : ""}`,
          right: tier === "ACTIVE_CHIP" ? "CHIP" : `${r.lat.toFixed(1)}°, ${r.lon.toFixed(1)}°`,
          payload: r.roi_id,
        });
      }
    }

    let satHits = 0;
    for (const s of satellites) {
      if (satHits >= (q ? 6 : 3)) break;
      if (
        !q ||
        s.name.toLowerCase().includes(q) ||
        s.sensor_class.toLowerCase().includes(q) ||
        String(s.norad_id).includes(q)
      ) {
        satHits += 1;
        out.push({
          kind: "sat",
          id: `sat:${s.norad_id}`,
          title: s.name,
          meta: `${s.sensor_class} · ${s.swath_km} km swath · NORAD ${s.norad_id}`,
          right: "SAT",
          payload: s.norad_id,
        });
      }
    }

    if (q || hazards.length > 0) {
      let hazHits = 0;
      for (const h of hazards) {
        if (hazHits >= (q ? 5 : 2)) break;
        if (!q || h.title.toLowerCase().includes(q) || h.kind.toLowerCase().includes(q) || h.source.includes(q)) {
          hazHits += 1;
          out.push({
            kind: "hazard",
            id: `haz:${h.event_id}`,
            title: h.title,
            meta: `${h.source.toUpperCase()} · ${h.kind} · ${h.time_utc.slice(0, 16).replace("T", " ")}Z`,
            right: h.magnitude !== null && h.source === "usgs" ? `M${h.magnitude.toFixed(1)}` : "EVENT",
            payload: h,
          });
        }
      }
    }

    if (q) {
      let cabHits = 0;
      for (const cb of subseaCables) {
        if (cabHits >= 4) break;
        const name = cb.properties?.name || "";
        if (name.toLowerCase().includes(q) || "cable".includes(q) || "subsea".includes(q)) {
          cabHits += 1;
          out.push({
            kind: "cable",
            id: `cab:${cb.properties?.id || name}`,
            title: name,
            meta: "TeleGeography Submarine Fiber Optic Cable",
            right: "CABLE",
            payload: cb,
          });
        }
      }
    }

    return out.slice(0, 20);
  }, [open, atlasRois, rois, satellites, hazards, subseaCables, query]);

  useEffect(() => {
    setActiveIdx(0);
  }, [query]);

  const commit = (idx: number) => {
    const chosen = matches[idx];
    if (!chosen) return;
    if (chosen.kind === "roi") onSelectRoi(chosen.payload);
    else if (chosen.kind === "sat") onSelectSatellite?.(chosen.payload);
    else if (chosen.kind === "hazard") onSelectHazard?.(chosen.payload);
    else if (chosen.kind === "corridor") onSelectCorridor?.(chosen.payload);
    else if (chosen.kind === "cable") onSelectCable?.(chosen.payload);
    onClose();
  };

  const renderIcon = (kind: PaletteItem["kind"]) => {
    if (kind === "sat") return <Satellite className="h-3.5 w-3.5 shrink-0 text-[#F2F4F7]" strokeWidth={1.5} />;
    if (kind === "hazard") return <Flame className="h-3.5 w-3.5 shrink-0 text-[#D66862]" strokeWidth={1.5} />;
    if (kind === "corridor") return <Compass className="h-3.5 w-3.5 shrink-0 text-[#8E949E]" strokeWidth={1.5} />;
    if (kind === "cable") return <Waves className="h-3.5 w-3.5 shrink-0 text-[#8E949E]" strokeWidth={1.5} />;
    return <Globe2 className="h-3.5 w-3.5 shrink-0 text-[#8E949E]" strokeWidth={1.5} />;
  };

  return (
    <dialog
      ref={dialogRef}
      aria-label="Global Atlas Command Palette"
      className="neton-dialog mt-[12vh] mb-auto"
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      onClose={() => {
        if (open) onClose();
      }}
      onMouseDown={(e) => {
        if (e.target === dialogRef.current) onClose();
      }}
    >
      {open && (
        <div className="neton-glass-popover w-full overflow-hidden rounded-[14px] text-[#F2F4F7]">
          <div className="flex items-center gap-2.5 border-b border-[rgba(255,255,255,0.08)] px-4 py-3">
            <Search className="h-4 w-4 shrink-0 text-[#8E949E]" strokeWidth={1.5} />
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
              aria-label="Search ROIs, satellites, hazards, subsea cables, and corridors"
              placeholder={`Search ${atlasRois.length || rois.length} ROIs, ${satellites.length} sats, quakes, cables…`}
              className="w-full bg-transparent text-[13px] text-[#F2F4F7] placeholder:text-[#5F6670] focus:outline-none"
            />
            <button
              type="button"
              onClick={onClose}
              className="shrink-0 rounded-[6px] border border-[rgba(255,255,255,0.12)] bg-[rgba(255,255,255,0.04)] px-2 py-0.5 text-[10.5px] font-medium text-[#8E949E] transition-colors hover:border-[rgba(255,255,255,0.22)] hover:text-[#F2F4F7]"
            >
              Esc
            </button>
          </div>

          <div
            role="listbox"
            aria-label="Search results"
            className="neton-scroller max-h-[380px] divide-y divide-[rgba(255,255,255,0.06)] overflow-y-auto"
          >
            {matches.length === 0 ? (
              <div className="px-4 py-8 text-center text-[12px] text-[#8E949E]">
                No matching ROIs, satellites, hazards, or cables.
              </div>
            ) : (
              matches.map((item, idx) => {
                const active = idx === activeIdx;
                return (
                  <button
                    key={item.id}
                    type="button"
                    role="option"
                    aria-selected={active}
                    onMouseEnter={() => setActiveIdx(idx)}
                    onClick={() => commit(idx)}
                    className={`flex w-full items-center justify-between gap-3 px-4 py-2.5 text-left transition-colors ${
                      active ? "bg-[rgba(255,255,255,0.07)]" : "hover:bg-[rgba(255,255,255,0.04)]"
                    }`}
                  >
                    <div className="flex min-w-0 items-center gap-3">
                      {renderIcon(item.kind)}
                      <div className="min-w-0">
                        <div className="neton-truncate text-[12.5px] font-medium text-[#F2F4F7]" title={item.title}>
                          {item.title}
                        </div>
                        <div className="neton-truncate mt-0.5 text-[11px] text-[#8E949E]" title={item.meta}>
                          {item.meta}
                        </div>
                      </div>
                    </div>
                    <span className="shrink-0 text-[10.5px] font-medium tabular-nums text-[#8E949E]">
                      {item.right}
                    </span>
                  </button>
                );
              })
            )}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.02)] px-4 py-2 text-[10.5px] text-[#5F6670]">
            <span>↑↓ navigate · ↵ jump</span>
            <span>T terminator · K subsea · W shock · R reset</span>
          </div>
        </div>
      )}
    </dialog>
  );
}
