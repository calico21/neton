"use client";

import { useMemo } from "react";
import { AlertTriangle, Clock, History, Radio } from "lucide-react";
import { formatUtcShort } from "@/lib/data_client";
import type { SurpriseEvent } from "@/lib/types";

export interface TimeTravelBarProps {
  events: SurpriseEvent[];
  tVMax: string;
  tKMax: string;
  tVCutoff: string;
  tKCutoff: string;
  liveMode: boolean;
  onChangeTV: (iso: string) => void;
  onChangeTK: (iso: string) => void;
  onToggleLive: () => void;
}

function toMs(iso: string): number {
  const t = new Date(iso).getTime();
  return Number.isNaN(t) ? 0 : t;
}

function tickColor(ev: SurpriseEvent): string {
  if (ev.relation === "CONTRADICTS") return "bg-signalCrimson";
  if (ev.max_abs_surprise >= 2.0) return "bg-signalAmber";
  if (ev.relation === "CORROBORATES") return "bg-signalEmerald";
  return "bg-signalCyan";
}

export function TimeTravelBar({
  events,
  tVMax,
  tKMax,
  tVCutoff,
  tKCutoff,
  liveMode,
  onChangeTV,
  onChangeTK,
  onToggleLive,
}: TimeTravelBarProps) {
  const { vMinMs, vMaxMs, kMinMs, kMaxMs } = useMemo(() => {
    const vMax = toMs(tVMax);
    const kMax = toMs(tKMax);

    let vMin = vMax - 7 * 86400 * 1000;
    let kMin = kMax - 7 * 86400 * 1000;

    if (events.length > 0) {
      const eventV = events.map((e) => toMs(e.acquired_at_utc)).filter((t) => t > 0);
      const eventK = events.map((e) => toMs(e.observed_published_at_utc)).filter((t) => t > 0);
      if (eventV.length > 0) vMin = Math.min(...eventV, vMax - 3600 * 1000);
      if (eventK.length > 0) kMin = Math.min(...eventK, kMax - 3600 * 1000);
    }

    if (vMax <= vMin) vMin = vMax - 3600 * 1000;
    if (kMax <= kMin) kMin = kMax - 3600 * 1000;

    return { vMinMs: vMin, vMaxMs: vMax, kMinMs: kMin, kMaxMs: kMax };
  }, [events, tVMax, tKMax]);

  const vCutoffMs = Math.max(vMinMs, Math.min(vMaxMs, toMs(tVCutoff) || vMaxMs));
  const kCutoffMs = Math.max(kMinMs, Math.min(kMaxMs, toMs(tKCutoff) || kMaxMs));

  const lookaheadFlag = !liveMode && vCutoffMs > kCutoffMs;

  const vTicks = useMemo(() => {
    const span = Math.max(1, vMaxMs - vMinMs);
    return events.map((ev) => ({
      id: ev.event_id,
      pct: Math.max(0, Math.min(100, ((toMs(ev.acquired_at_utc) - vMinMs) / span) * 100)),
      color: tickColor(ev),
      title: `T_v ${formatUtcShort(ev.acquired_at_utc)} · ${ev.roi_id} (${ev.relation}, max|S|=${ev.max_abs_surprise.toFixed(2)})`,
    }));
  }, [events, vMinMs, vMaxMs]);

  const kTicks = useMemo(() => {
    const span = Math.max(1, kMaxMs - kMinMs);
    return events.map((ev) => ({
      id: ev.event_id,
      pct: Math.max(0, Math.min(100, ((toMs(ev.observed_published_at_utc) - kMinMs) / span) * 100)),
      color: tickColor(ev),
      title: `T_k ${formatUtcShort(ev.observed_published_at_utc)} · ${ev.roi_id} (${ev.relation}, max|S|=${ev.max_abs_surprise.toFixed(2)})`,
    }));
  }, [events, kMinMs, kMaxMs]);

  const vPct = ((vCutoffMs - vMinMs) / Math.max(1, vMaxMs - vMinMs)) * 100;
  const kPct = ((kCutoffMs - kMinMs) / Math.max(1, kMaxMs - kMinMs)) * 100;

  return (
    <footer className="border-t border-hairline bg-panel/95 px-4 py-2 text-[#E5EDF5] backdrop-blur-sm">
      <div className="flex flex-col gap-2 md:flex-row md:items-center md:gap-4">
        {/* LIVE / REPLAY Toggle */}
        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            onClick={onToggleLive}
            className={`flex items-center gap-1.5 rounded border px-2.5 py-1.5 font-mono text-[10px] font-semibold uppercase tracking-wider transition ${
              liveMode
                ? "border-signalEmerald/60 bg-signalEmerald/15 text-signalEmerald"
                : "border-signalAmber/60 bg-signalAmber/15 text-signalAmber"
            }`}
          >
            {liveMode ? (
              <>
                <span className="h-2 w-2 animate-pulse rounded-full bg-signalEmerald" />
                <Radio className="h-3 w-3" />
                <span>LIVE</span>
              </>
            ) : (
              <>
                <History className="h-3 w-3" />
                <span>REPLAY</span>
              </>
            )}
          </button>
          {lookaheadFlag && (
            <span
              className="flex items-center gap-1 rounded border border-signalAmber/50 bg-signalAmber/10 px-1.5 py-1 font-mono text-[9px] text-signalAmber"
              title="Valid Time T_v exceeds Knowledge Time T_k; dual-time queries still filter ingested_at <= T_k first."
            >
              <AlertTriangle className="h-3 w-3" />
              T_v &gt; T_k
            </span>
          )}
        </div>

        {/* Dual-Time Scrubbers */}
        <div className="grid flex-1 grid-cols-1 gap-2 sm:grid-cols-2 sm:gap-4">
          {/* Valid Time (T_v) */}
          <div className="min-w-0">
            <div className="mb-1 flex items-center justify-between gap-2 font-mono text-[10px]">
              <span className="flex items-center gap-1 font-semibold text-signalCyan">
                <Clock className="h-3 w-3" />
                Valid Time (T_v)
              </span>
              <span className="truncate text-[#E5EDF5]">{formatUtcShort(tVCutoff)}</span>
            </div>
            <div className="relative flex h-5 items-center">
              <div className="absolute inset-x-0 h-1.5 rounded bg-obsidian border border-hairline">
                <div
                  className="h-full rounded-l bg-signalCyan/40"
                  style={{ width: `${vPct}%` }}
                />
              </div>
              {vTicks.map((t) => (
                <span
                  key={t.id}
                  title={t.title}
                  className={`pointer-events-none absolute top-0.5 h-4 w-0.5 rounded-full opacity-85 ${t.color}`}
                  style={{ left: `${t.pct}%` }}
                />
              ))}
              <input
                type="range"
                min={vMinMs}
                max={vMaxMs}
                step={1000}
                value={vCutoffMs}
                onChange={(e) => onChangeTV(new Date(Number(e.target.value)).toISOString())}
                aria-label="Valid time T_v scrubber"
                className="relative z-10 h-4 w-full cursor-pointer appearance-none bg-transparent accent-signalCyan"
              />
            </div>
          </div>

          {/* Knowledge Time (T_k) */}
          <div className="min-w-0">
            <div className="mb-1 flex items-center justify-between gap-2 font-mono text-[10px]">
              <span className="flex items-center gap-1 font-semibold text-signalAmber">
                <Clock className="h-3 w-3" />
                Knowledge Time (T_k)
              </span>
              <span className="truncate text-[#E5EDF5]">{formatUtcShort(tKCutoff)}</span>
            </div>
            <div className="relative flex h-5 items-center">
              <div className="absolute inset-x-0 h-1.5 rounded bg-obsidian border border-hairline">
                <div
                  className="h-full rounded-l bg-signalAmber/40"
                  style={{ width: `${kPct}%` }}
                />
              </div>
              {kTicks.map((t) => (
                <span
                  key={t.id}
                  title={t.title}
                  className={`pointer-events-none absolute top-0.5 h-4 w-0.5 rounded-full opacity-85 ${t.color}`}
                  style={{ left: `${t.pct}%` }}
                />
              ))}
              <input
                type="range"
                min={kMinMs}
                max={kMaxMs}
                step={1000}
                value={kCutoffMs}
                onChange={(e) => onChangeTK(new Date(Number(e.target.value)).toISOString())}
                aria-label="Knowledge time T_k scrubber"
                className="relative z-10 h-4 w-full cursor-pointer appearance-none bg-transparent accent-signalAmber"
              />
            </div>
          </div>
        </div>
      </div>
    </footer>
  );
}
