"use client";

import { useMemo } from "react";
import { AlertTriangle, ArrowDownRight, ArrowUpLeft, Moon, Satellite, Sun, X, Zap } from "lucide-react";
import { ATLAS_CATEGORY_META, ATLAS_CHANNEL_META } from "@/lib/corridors";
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
    <div className="flex h-full w-full flex-col bg-surface text-ink">
      <header className="flex items-start justify-between gap-3 border-b border-rule px-5 py-4">
        <div className="min-w-0">
          <div className="mb-1 flex flex-wrap items-center gap-x-2 gap-y-1 font-mono text-[11px]">
            <span
              aria-hidden="true"
              className="h-2 w-2 rounded-full"
              style={{ backgroundColor: catMeta.color }}
            />
            <span className="uppercase tracking-wide text-inkSecondary">{catMeta.label}</span>
            <span className="text-inkSubtle">·</span>
            <span className="text-inkMuted">{roi.sub_sector.replace(/_/g, " ")}</span>
            <span className="rounded-[2px] border border-ruleCtrl px-1.5 py-0.5 text-[11px] text-inkSecondary">
              Atlas
            </span>
          </div>
          <h2 className="text-[16px] font-semibold leading-tight text-ink">
            {roi.name}
          </h2>
          <p className="mt-1 font-mono text-[11px] tabular-nums text-inkMuted">
            {roi.country_iso} · {roi.region} · {roi.lat.toFixed(3)}°, {roi.lon.toFixed(3)}°
          </p>
        </div>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close Atlas ROI inspector"
          className="rounded-[2px] border border-transparent p-1 text-inkMuted transition-colors hover:border-ruleCtrl hover:text-ink"
        >
          <X className="h-4 w-4" strokeWidth={1.5} />
        </button>
      </header>

      <div className="neton-scroller neton-scroll-shadows flex-1 divide-y divide-rule overflow-y-auto">
        {/* Solar & Next EO Pass Bar */}
        <section className="space-y-2.5 px-5 py-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1.5 font-mono text-[11px]">
              {isDay ? (
                <>
                  <Sun className="h-3.5 w-3.5 text-warn" strokeWidth={1.6} />
                  <span className="text-warn">DAYLIGHT</span>
                </>
              ) : (
                <>
                  <Moon className="h-3.5 w-3.5 text-accent" strokeWidth={1.6} />
                  <span className="text-accent">NIGHT (SAR ONLY)</span>
                </>
              )}
              <span className="text-inkSubtle">· {localSolar} local solar</span>
            </div>
            <button
              type="button"
              onClick={() => onSimulateShock(roi.roi_id)}
              className="flex min-h-[28px] items-center gap-1.5 rounded-[2px] border border-crit/70 bg-elevated px-2.5 py-1 font-mono text-[11px] text-crit transition-colors hover:border-crit hover:bg-crit/15"
            >
              <Zap className="h-3 w-3" strokeWidth={1.6} />
              <span>Shock Sim</span>
            </button>
          </div>

          <div className="grid grid-cols-2 gap-2 font-mono text-[11px]">
            <div className="rounded-[2px] border border-rule bg-canvas px-2.5 py-2">
              <div className="flex items-center gap-1.5 text-[11px] text-inkSubtle">
                <Satellite className="h-3 w-3 text-ok" strokeWidth={1.5} />
                <span>Next S2 (Optical)</span>
              </div>
              <div className="mt-1 tabular-nums text-ink">
                {nextPasses.nextS2
                  ? `${formatMinutesCompact(nextPasses.nextS2.inMinutes)} · ${nextPasses.nextS2.satName}`
                  : ">72h"}
              </div>
            </div>
            <div className="rounded-[2px] border border-rule bg-canvas px-2.5 py-2">
              <div className="flex items-center gap-1.5 text-[11px] text-inkSubtle">
                <Satellite className="h-3 w-3 text-accent" strokeWidth={1.5} />
                <span>Next S1 (SAR)</span>
              </div>
              <div className="mt-1 tabular-nums text-ink">
                {nextPasses.nextS1
                  ? `${formatMinutesCompact(nextPasses.nextS1.inMinutes)} · ${nextPasses.nextS1.satName}`
                  : ">72h"}
              </div>
            </div>
          </div>
        </section>

        {/* Nearby Hazards */}
        {nearbyAlerts.length > 0 && (
          <section className="px-5 py-3.5">
            <div className="mb-2 flex items-center gap-1.5 font-mono text-[11px] uppercase tracking-wide text-crit">
              <AlertTriangle className="h-3.5 w-3.5" strokeWidth={1.6} />
              <span>Active Proximity Hazards (&lt;250 km)</span>
            </div>
            <div className="space-y-1.5">
              {nearbyAlerts.map((a) => (
                <div
                  key={a.alertId}
                  className="flex items-center justify-between gap-2 rounded-[2px] border border-crit/40 bg-elevated px-2.5 py-1.5 text-[11px]"
                >
                  <span className="neton-truncate text-ink" title={a.hazard.title}>
                    {a.hazard.title}
                  </span>
                  <span className="shrink-0 font-mono text-[11px] tabular-nums text-crit">
                    {Math.round(a.distanceKm)} km
                  </span>
                </div>
              ))}
            </div>
          </section>
        )}

        {/* Provenance & Metadata */}
        <section className="grid grid-cols-2 gap-x-4 gap-y-2.5 px-5 py-3.5 font-mono text-[11px]">
          <div>
            <div className="text-[11px] text-inkSubtle">H3 r5 / r7</div>
            <div className="neton-truncate text-ink" title={roi.h3_r5}>{roi.h3_r5}</div>
            <div className="neton-truncate text-inkMuted" title={roi.h3_r7}>{roi.h3_r7}</div>
          </div>
          <div>
            <div className="text-[11px] text-inkSubtle">Importance</div>
            <div className="tabular-nums text-ink">
              {"★".repeat(roi.importance)}
              {"☆".repeat(5 - roi.importance)} ({roi.importance}/5)
            </div>
          </div>
          {roi.un_locode && (
            <div>
              <div className="text-[11px] text-inkSubtle">UN/LOCODE</div>
              <div className="text-ink">{roi.un_locode}</div>
            </div>
          )}
          {roi.qid && (
            <div>
              <div className="text-[11px] text-inkSubtle">Wikidata QID</div>
              <div className="text-ink">{roi.qid}</div>
            </div>
          )}
        </section>

        {/* Linked Tickers */}
        {roi.linked_tickers.length > 0 && (
          <section className="px-5 py-3.5">
            <div className="mb-2 text-[12px] font-medium text-inkSecondary">
              Linked Public Context (Read-Only)
            </div>
            <div className="flex flex-wrap gap-1.5">
              {roi.linked_tickers.map((t) => (
                <span
                  key={t}
                  className="rounded-[2px] border border-rule bg-canvas px-2 py-0.5 font-mono text-[11px] text-inkSecondary"
                >
                  {t}
                </span>
              ))}
            </div>
          </section>
        )}

        {/* Upstream Suppliers */}
        <section className="px-5 py-3.5">
          <div className="mb-2 flex items-center gap-1.5 text-[12px] font-medium text-warn">
            <ArrowUpLeft className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span>Upstream Inputs ({upstream.length})</span>
          </div>
          {upstream.length === 0 ? (
            <div className="text-[12px] text-inkSubtle">Primary origin node (no upstream edges).</div>
          ) : (
            <div className="space-y-1">
              {upstream.map(({ edge, peer }) => (
                <button
                  key={edge.edge_id}
                  type="button"
                  onClick={() => peer && onSelectRoi(peer.roi_id)}
                  className="flex w-full items-center justify-between gap-2 rounded-[2px] border border-ruleSubtle bg-canvas px-2.5 py-2 text-left transition-colors hover:border-ruleCtrl hover:bg-elevated"
                >
                  <div className="min-w-0">
                    <div className="neton-truncate text-[12px] text-ink" title={peer?.name}>
                      {peer?.name}
                    </div>
                    <div className="neton-truncate font-mono text-[11px] text-inkSubtle">
                      {edge.commodity} · {edge.mode} · lag {edge.lag_days}d · σ={edge.substitutability_sigma}
                    </div>
                  </div>
                  <span
                    className="shrink-0 font-mono text-[11px] tabular-nums"
                    style={{ color: ATLAS_CHANNEL_META[edge.channel].color }}
                  >
                    w {edge.weight.toFixed(2)}
                  </span>
                </button>
              ))}
            </div>
          )}
        </section>

        {/* Downstream Customers */}
        <section className="px-5 py-3.5">
          <div className="mb-2 flex items-center gap-1.5 text-[12px] font-medium text-ok">
            <ArrowDownRight className="h-3.5 w-3.5" strokeWidth={1.6} />
            <span>Downstream Flows ({downstream.length})</span>
          </div>
          {downstream.length === 0 ? (
            <div className="text-[12px] text-inkSubtle">Terminal destination node (no downstream edges).</div>
          ) : (
            <div className="space-y-1">
              {downstream.map(({ edge, peer }) => (
                <button
                  key={edge.edge_id}
                  type="button"
                  onClick={() => peer && onSelectRoi(peer.roi_id)}
                  className="flex w-full items-center justify-between gap-2 rounded-[2px] border border-ruleSubtle bg-canvas px-2.5 py-2 text-left transition-colors hover:border-ruleCtrl hover:bg-elevated"
                >
                  <div className="min-w-0">
                    <div className="neton-truncate text-[12px] text-ink" title={peer?.name}>
                      {peer?.name}
                    </div>
                    <div className="neton-truncate font-mono text-[11px] text-inkSubtle">
                      {edge.commodity} · {edge.mode} · lag {edge.lag_days}d · σ={edge.substitutability_sigma}
                    </div>
                  </div>
                  <span
                    className="shrink-0 font-mono text-[11px] tabular-nums"
                    style={{ color: ATLAS_CHANNEL_META[edge.channel].color }}
                  >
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
