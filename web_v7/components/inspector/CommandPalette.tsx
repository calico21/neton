"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Compass, Flame, Globe2, Satellite, Search, Waves } from "lucide-react";
import { CORRIDOR_BOOKMARKS, type CorridorBookmark } from "@/lib/corridors";
import type { AtlasRoi, HazardEvent, SubseaCableFeature, TleRecord } from "@/lib/types";

export interface CommandPaletteProps {
  open: boolean;
  rois: Array<{ roi_id: string; name: string; country: string; region: string; category: string; lat: number; lon: number; linked_node_ids?: string[] }>;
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
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (open) {
      setQuery("");
      setActiveIdx(0);
      window.setTimeout(() => inputRef.current?.focus(), 0);
    }
  }, [open]);

  const matches = useMemo<PaletteItem[]>(() => {
    const q = query.trim().toLowerCase();
    const out: PaletteItem[] = [];

    // 1. Corridors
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

    // 2. Atlas ROIs (or legacy ROIs fallback)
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

    // 3. Satellites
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

    // 4. Active Hazards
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

    // 5. Submarine Cables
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
  }, [atlasRois, rois, satellites, hazards, subseaCables, query]);

  useEffect(() => {
    setActiveIdx(0);
  }, [query]);

  if (!open) return null;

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
    if (kind === "sat") return <Satellite className="h-3.5 w-3.5 shrink-0 text-accent" strokeWidth={1.5} />;
    if (kind === "hazard") return <Flame className="h-3.5 w-3.5 shrink-0 text-crit" strokeWidth={1.5} />;
    if (kind === "corridor") return <Compass className="h-3.5 w-3.5 shrink-0 text-ok" strokeWidth={1.5} />;
    if (kind === "cable") return <Waves className="h-3.5 w-3.5 shrink-0 text-[#3EC6DE]" strokeWidth={1.5} />;
    return <Globe2 className="h-3.5 w-3.5 shrink-0 text-inkMuted" strokeWidth={1.5} />;
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-canvas/70 pt-[12vh]"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Global Atlas Command Palette"
        className="w-full max-w-[580px] border border-rule bg-surface text-ink shadow-2xl"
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
            placeholder={`Search ${atlasRois.length || rois.length} ROIs, ${satellites.length} satellites, quakes, subsea cables, corridors…`}
            className="w-full bg-transparent text-[13px] text-ink placeholder:text-inkDim focus:outline-none"
          />
          <span className="shrink-0 font-mono text-[10px] text-inkDim">ESC</span>
        </div>

        <div className="max-h-[380px] divide-y divide-ruleSubtle overflow-y-auto">
          {matches.length === 0 ? (
            <div className="px-4 py-6 text-center text-[12px] text-inkDim">
              No matching ROIs, satellites, hazards, or cables.
            </div>
          ) : (
            matches.map((item, idx) => {
              const active = idx === activeIdx;
              return (
                <button
                  key={item.id}
                  type="button"
                  onMouseEnter={() => setActiveIdx(idx)}
                  onClick={() => commit(idx)}
                  className={`flex w-full items-center justify-between gap-3 px-3.5 py-2 text-left transition-colors ${
                    active ? "bg-elevated" : ""
                  }`}
                >
                  <div className="flex min-w-0 items-center gap-2.5">
                    {renderIcon(item.kind)}
                    <div className="min-w-0">
                      <div className="truncate text-[12px] font-medium text-ink">
                        {item.title}
                      </div>
                      <div className="mt-0.5 truncate font-mono text-[10px] text-inkDim">
                        {item.meta}
                      </div>
                    </div>
                  </div>
                  <span className="shrink-0 font-mono text-[9.5px] tabular-nums text-inkMuted">
                    {item.right}
                  </span>
                </button>
              );
            })
          )}
        </div>

        <div className="flex items-center justify-between border-t border-rule px-3.5 py-1.5 font-mono text-[10px] text-inkDim">
          <span>↑↓ navigate · ↵ jump</span>
          <span>T day/night · K subsea · W shock · R reset</span>
        </div>
      </div>
    </div>
  );
}
