"use client";

import { useMemo } from "react";
import { AlertTriangle, ArrowDownRight, ArrowUpLeft, Moon, Satellite, Sun, X, Zap } from "lucide-react";
import { ATLAS_CATEGORY_META } from "@/lib/corridors";
import { formatLocalSolarTime, isDaylightAt } from "@/lib/solar_math";
import type { AtlasRoi, GlobalAtlasPayload, HazardRoiAlert, TleRecord } from "@/lib/types";
import {
  compileSatRecs,
  computeNextPassesForRoi,
  formatMinutesCompact,
} from "@/components/globe/orbital_math";

export interface AtlasRoiDrawerProps {
  roi: AtlasRoi;
  atlas: GlobalAtlasPayload;
  tles: TleRecord[];
  hazardAlerts: HazardRoiAlert[];
  simTimeMs: number;
  onSelectRoi: (roiId: string) => void;
  onSimulateShock: (roiId: string) => void;
  onClose: () => void;
}

export function AtlasRoiDrawer({
  roi,
  atlas,
  tles,
  hazardAlerts,
  simTimeMs,
  onSelectRoi,
  onSimulateShock,
  onClose,
}: AtlasRoiDrawerProps) {
  const refDate = useMemo(() => new Date(simTimeMs), [simTimeMs]);
  const isDay = useMemo(() => isDaylightAt(roi.lat, roi.lon, refDate), [roi.lat, roi.lon, refDate]);
  const localSolar = useMemo(() => formatLocalSolarTime(roi.lon, refDate), [roi.lon, refDate]);

  const nextPasses = useMemo(() => {
    const compiled = compileSatRecs(tles);
    return computeNextPassesForRoi(compiled, roi.lat, roi.lon, refDate, 72);
  }, [tles, roi.lat, roi.lon, refDate]);

  const nearbyAlerts = useMemo(
    () => hazardAlerts.filter((a) => a.roi.roi_id === roi.roi_id),
    [hazardAlerts, roi.roi_id],
  );

  const { upstream, downstream } = useMemo(() => {
    const byId = new Map(atlas.rois.map((r) => [r.roi_id, r]));
    const up = atlas.edges
      .filter((e) => e.dst === roi.roi_id)
      .map((e) => ({ edge: e, peer: byId.get(e.src) }))
      .filter((x) => Boolean(x.peer))
      .sort((a, b) => b.edge.weight - a.edge.weight);
    const dn = atlas.edges
      .filter((e) => e.src === roi.roi_id)
      .map((e) => ({ edge: e, peer: byId.get(e.dst) }))
      .filter((x) => Boolean(x.peer))
      .sort((a, b) => b.edge.weight - a.edge.weight);
    return { upstream: up, downstream: dn };
  }, [atlas, roi.roi_id]);

  const catMeta = ATLAS_CATEGORY_META[roi.category];

  return (
    <div className="neton-matte-panel flex h-full w-full flex-col overflow-hidden rounded-[16px] text-[#F2F4F7]">
      <header className="flex items-start justify-between gap-3 border-b border-[rgba(255,255,255,0.08)] px-5 py-4">
        <div className="min-w-0">
          <div className="mb-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[10.5px]">
            <span
              aria-hidden="true"
              className="h-1.5 w-1.5 rounded-full bg-[#F2F4F7]"
            />
            <span className="uppercase tracking-wider text-[#8E949E]">{catMeta.label}</span>
            <span className="text-[#5F6670]">•</span>
            <span className="text-[#8E949E]">{roi.sub_sector.replace(/_/g, " ")}</span>
            <span className="rounded-full border border-[rgba(255,255,255,0.12)] px-2 py-0.5 text-[10px] text-[#8E949E]">
              Atlas
            </span>
          </div>
          <h2 className="text-[16px] font-semibold leading-tight tracking-[-0.015em] text-[#F2F4F7]">
            {roi.name}
          </h2>
          <p className="mt-1 text-[11px] tabular-nums text-[#8E949E]">
            {roi.country_iso} • {roi.region} • {roi.lat.toFixed(3)}°, {roi.lon.toFixed(3)}°
          </p>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close Atlas ROI inspector"
          className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-[rgba(255,255,255,0.10)] bg-[rgba(255,255,255,0.03)] text-[#8E949E] transition-colors hover:border-[rgba(255,255,255,0.22)] hover:text-[#F2F4F7]"
        >
          <X className="h-3.5 w-3.5" strokeWidth={1.6} />
        </button>
      </header>

      <div className="neton-scroller flex-1 divide-y divide-[rgba(255,255,255,0.08)] overflow-y-auto">
        {/* Solar & Next EO Pass Bar */}
        <section className="space-y-3 px-5 py-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 text-[11px]">
              {isDay ? (
                <>
                  <Sun className="h-3.5 w-3.5 text-[#D9A85B]" strokeWidth={1.6} />
                  <span className="font-medium text-[#D9A85B]">Daylight</span>
                </>
              ) : (
                <>
                  <Moon className="h-3.5 w-3.5 text-[#8E949E]" strokeWidth={1.6} />
                  <span className="font-medium text-[#F2F4F7]">Night (SAR only)</span>
                </>
              )}
              <span className="text-[#5F6670]">• {localSolar} local solar</span>
            </div>
            <button
              type="button"
              onClick={() => onSimulateShock(roi.roi_id)}
              className="flex h-[28px] items-center gap-1.5 rounded-[7px] bg-[#FFFFFF] px-2.5 text-[11px] font-semibold text-[#0B0D0F] transition-colors hover:bg-[#E8EAED]"
            >
              <Zap className="h-3 w-3 text-[#D66862]" strokeWidth={1.8} />
              <span>Shock Sim</span>
            </button>
          </div>

          <div className="grid grid-cols-2 gap-2 text-[11px]">
            <div className="neton-kpi-tile px-3 py-2">
              <div className="flex items-center gap-1.5 text-[#8E949E]">
                <Satellite className="h-3 w-3 text-[#4CC38A]" strokeWidth={1.5} />
                <span>Next S2</span>
              </div>
              <div className="mt-1 font-medium tabular-nums text-[#F2F4F7]">
                {nextPasses.nextS2
                  ? `${formatMinutesCompact(nextPasses.nextS2.inMinutes)} • ${nextPasses.nextS2.satName}`
                  : ">72h"}
              </div>
            </div>
            <div className="neton-kpi-tile px-3 py-2">
              <div className="flex items-center gap-1.5 text-[#8E949E]">
                <Satellite className="h-3 w-3 text-[#D9A85B]" strokeWidth={1.5} />
                <span>Next S1</span>
              </div>
              <div className="mt-1 font-medium tabular-nums text-[#F2F4F7]">
                {nextPasses.nextS1
                  ? `${formatMinutesCompact(nextPasses.nextS1.inMinutes)} • ${nextPasses.nextS1.satName}`
                  : ">72h"}
              </div>
            </div>
          </div>
        </section>

        {/* Nearby Hazards */}
        {nearbyAlerts.length > 0 && (
          <section className="px-5 py-3.5">
            <div className="mb-2 flex items-center gap-1.5 text-[11px] font-medium uppercase tracking-wider text-[#D66862]">
              <AlertTriangle className="h-3.5 w-3.5" strokeWidth={1.6} />
              <span>Proximity Hazards (&lt;250 km)</span>
            </div>
            <div className="space-y-1.5">
              {nearbyAlerts.map((a) => (
                <div
                  key={a.alertId}
                  className="flex items-center justify-between gap-2 rounded-[8px] border border-[rgba(214,104,98,0.35)] bg-[rgba(214,104,98,0.08)] px-2.5 py-1.5 text-[11px]"
                >
                  <span className="neton-truncate text-[#F2F4F7]" title={a.hazard.title}>
                    {a.hazard.title}
                  </span>
                  <span className="shrink-0 font-medium tabular-nums text-[#D66862]">
                    {Math.round(a.distanceKm)} km
                  </span>
                </div>
              ))}
            </div>
          </section>
        )}

        {/* Provenance & Metadata */}
        <section className="grid grid-cols-2 gap-x-4 gap-y-2.5 px-5 py-3.5 text-[11px]">
          <div>
            <div className="text-[#5F6670]">H3 r5 / r7</div>
            <div className="neton-truncate font-mono text-[#F2F4F7]" title={roi.h3_r5}>{roi.h3_r5}</div>
            <div className="neton-truncate font-mono text-[#8E949E]" title={roi.h3_r7}>{roi.h3_r7}</div>
          </div>
          <div>
            <div className="text-[#5F6670]">Importance</div>
            <div className="tabular-nums text-[#F2F4F7]">
              {"★".repeat(roi.importance)}
              {"☆".repeat(5 - roi.importance)} ({roi.importance}/5)
            </div>
          </div>
          {roi.un_locode && (
            <div>
              <div className="text-[#5F6670]">UN/LOCODE</div>
              <div className="font-mono text-[#F2F4F7]">{roi.un_locode}</div>
            </div>
          )}
          {roi.qid && (
            <div>
              <div className="text-[#5F6670]">Wikidata QID</div>
              <div className="font-mono text-[#F2F4F7]">{roi.qid}</div>
            </div>
          )}
        </section>

        {/* Linked Tickers */}
        {roi.linked_tickers.length > 0 && (
          <section className="px-5 py-3.5">
            <div className="mb-2 text-[11.5px] font-medium text-[#8E949E]">
              Linked Public Context (Read-Only)
            </div>
            <div className="flex flex-wrap gap-1.5">
              {roi.linked_tickers.map((t) => (
                <span
                  key={t}
                  className="rounded-[6px] border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] px-2 py-0.5 font-mono text-[10.5px] text-[#8E949E]"
                >
                  {t}
                </span>
              ))}
            </div>
          </section>
        )}

        {/* Upstream Suppliers */}
        <section className="px-5 py-3.5">
          <div className="mb-2 flex items-center gap-1.5 text-[11.5px] font-medium text-[#D9A85B]">
            <ArrowUpLeft className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span>Upstream Inputs ({upstream.length})</span>
          </div>
          {upstream.length === 0 ? (
            <div className="text-[11.5px] text-[#5F6670]">Primary origin node (no upstream edges).</div>
          ) : (
            <div className="space-y-1.5">
              {upstream.map(({ edge, peer }) => (
                <button
                  key={edge.edge_id}
                  type="button"
                  onClick={() => peer && onSelectRoi(peer.roi_id)}
                  className="flex w-full items-center justify-between gap-2 rounded-[8px] border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] px-2.5 py-2 text-left transition-colors hover:border-[rgba(255,255,255,0.18)] hover:bg-[rgba(255,255,255,0.06)]"
                >
                  <div className="min-w-0">
                    <div className="neton-truncate text-[12px] font-medium text-[#F2F4F7]" title={peer?.name}>
                      {peer?.name}
                    </div>
                    <div className="neton-truncate mt-0.5 text-[10.5px] text-[#8E949E]">
                      {edge.commodity} • {edge.mode} • lag {edge.lag_days}d • σ={edge.substitutability_sigma}
                    </div>
                  </div>
                  <span className="shrink-0 text-[11px] font-medium tabular-nums text-[#D9A85B]">
                    w {edge.weight.toFixed(2)}
                  </span>
                </button>
              ))}
            </div>
          )}
        </section>

        {/* Downstream Customers */}
        <section className="px-5 py-3.5">
          <div className="mb-2 flex items-center gap-1.5 text-[11.5px] font-medium text-[#4CC38A]">
            <ArrowDownRight className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span>Downstream Flows ({downstream.length})</span>
          </div>
          {downstream.length === 0 ? (
            <div className="text-[11.5px] text-[#5F6670]">Terminal destination node (no downstream edges).</div>
          ) : (
            <div className="space-y-1.5">
              {downstream.map(({ edge, peer }) => (
                <button
                  key={edge.edge_id}
                  type="button"
                  onClick={() => peer && onSelectRoi(peer.roi_id)}
                  className="flex w-full items-center justify-between gap-2 rounded-[8px] border border-[rgba(255,255,255,0.08)] bg-[rgba(255,255,255,0.03)] px-2.5 py-2 text-left transition-colors hover:border-[rgba(255,255,255,0.18)] hover:bg-[rgba(255,255,255,0.06)]"
                >
                  <div className="min-w-0">
                    <div className="neton-truncate text-[12px] font-medium text-[#F2F4F7]" title={peer?.name}>
                      {peer?.name}
                    </div>
                    <div className="neton-truncate mt-0.5 text-[10.5px] text-[#8E949E]">
                      {edge.commodity} • {edge.mode} • lag {edge.lag_days}d • σ={edge.substitutability_sigma}
                    </div>
                  </div>
                  <span className="shrink-0 text-[11px] font-medium tabular-nums text-[#4CC38A]">
                    w {edge.weight.toFixed(2)}
                  </span>
                </button>
              ))}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
