"use client";

import { useMemo } from "react";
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
  if (ev.relation === "CONTRADICTS") return "var(--signal-crit)";
  if (ev.max_abs_surprise >= 2.0) return "var(--signal-warn)";
  if (ev.relation === "CORROBORATES") return "var(--signal-ok)";
  return "var(--accent)";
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
      title: `T_v ${formatUtcShort(ev.acquired_at_utc)} · ${ev.roi_id}`,
    }));
  }, [events, vMinMs, vMaxMs]);

  const kTicks = useMemo(() => {
    const span = Math.max(1, kMaxMs - kMinMs);
    return events.map((ev) => ({
      id: ev.event_id,
      pct: Math.max(0, Math.min(100, ((toMs(ev.observed_published_at_utc) - kMinMs) / span) * 100)),
      color: tickColor(ev),
      title: `T_k ${formatUtcShort(ev.observed_published_at_utc)} · ${ev.roi_id}`,
    }));
  }, [events, kMinMs, kMaxMs]);

  const vPct = ((vCutoffMs - vMinMs) / Math.max(1, vMaxMs - vMinMs)) * 100;
  const kPct = ((kCutoffMs - kMinMs) / Math.max(1, kMaxMs - kMinMs)) * 100;

  return (
    <footer
      aria-label="Dual-time replay controls"
      className="flex h-[48px] shrink-0 items-center gap-4 border-t border-rule bg-surface px-3.5 text-ink"
    >
      {/* Live / Replay Switch */}
      <button
        type="button"
        aria-pressed={liveMode}
        onClick={onToggleLive}
        className="flex min-h-[28px] shrink-0 items-center gap-2 rounded-[2px] border border-ruleCtrl bg-elevated px-2.5 py-1 font-mono text-[11px] transition-colors hover:border-ruleCtrlHover"
      >
        <span
          aria-hidden="true"
          className={`h-[6px] w-[6px] rounded-full ${liveMode ? "bg-ok" : "bg-warn"}`}
        />
        <span className={liveMode ? "text-ink" : "text-warn"}>
          {liveMode ? "Live" : "Replay"}
        </span>
      </button>

      {/* Valid Time (T_v) Ruler */}
      <div className="flex min-w-0 flex-1 items-center gap-2.5">
        <label
          htmlFor="neton-tv-scrubber"
          className="hidden shrink-0 font-mono text-[11px] text-inkMuted sm:inline"
        >
          Valid <span className="text-accent">T_v</span>
        </label>
        <div className="relative flex h-5 flex-1 items-center">
          <div className="absolute inset-x-0 h-[3px] rounded-[1px] bg-sunken ring-1 ring-ruleCtrl/60">
            <div className="h-full bg-accent/80" style={{ width: `${vPct}%` }} />
          </div>
          {vTicks.map((t) => (
            <span
              key={t.id}
              title={t.title}
              aria-hidden="true"
              className="pointer-events-none absolute h-2.5 w-px opacity-80"
              style={{ left: `${t.pct}%`, backgroundColor: t.color }}
            />
          ))}
          <input
            id="neton-tv-scrubber"
            type="range"
            min={vMinMs}
            max={vMaxMs}
            step={1000}
            value={vCutoffMs}
            onChange={(e) => onChangeTV(new Date(Number(e.target.value)).toISOString())}
            aria-label="Valid time T_v scrubber"
            className="neton-ruler relative z-10 h-5 w-full cursor-ew-resize appearance-none bg-transparent"
          />
        </div>
        <span className="hidden shrink-0 font-mono text-[11px] tabular-nums text-inkSecondary lg:inline">
          {formatUtcShort(tVCutoff).slice(0, 16)}Z
        </span>
      </div>

      <span aria-hidden="true" className="h-4 w-px shrink-0 bg-rule" />

      {/* Knowledge Time (T_k) Ruler */}
      <div className="flex min-w-0 flex-1 items-center gap-2.5">
        <label
          htmlFor="neton-tk-scrubber"
          className="hidden shrink-0 font-mono text-[11px] text-inkMuted sm:inline"
        >
          Known <span className="text-warn">T_k</span>
        </label>
        <div className="relative flex h-5 flex-1 items-center">
          <div className="absolute inset-x-0 h-[3px] rounded-[1px] bg-sunken ring-1 ring-ruleCtrl/60">
            <div className="h-full bg-warn/80" style={{ width: `${kPct}%` }} />
          </div>
          {kTicks.map((t) => (
            <span
              key={t.id}
              title={t.title}
              aria-hidden="true"
              className="pointer-events-none absolute h-2.5 w-px opacity-80"
              style={{ left: `${t.pct}%`, backgroundColor: t.color }}
            />
          ))}
          <input
            id="neton-tk-scrubber"
            type="range"
            min={kMinMs}
            max={kMaxMs}
            step={1000}
            value={kCutoffMs}
            onChange={(e) => onChangeTK(new Date(Number(e.target.value)).toISOString())}
            aria-label="Knowledge time T_k scrubber"
            className="neton-ruler relative z-10 h-5 w-full cursor-ew-resize appearance-none bg-transparent"
          />
        </div>
        <span className="hidden shrink-0 font-mono text-[11px] tabular-nums text-inkSecondary lg:inline">
          {formatUtcShort(tKCutoff).slice(0, 16)}Z
        </span>
      </div>

      {lookaheadFlag && (
        <span
          role="status"
          className="shrink-0 rounded-[2px] border border-warn/60 bg-elevated px-2 py-0.5 font-mono text-[11px] text-warn"
          title="Valid time T_v exceeds Knowledge time T_k; queries still enforce ingested_at <= T_k first."
        >
          T_v &gt; T_k
        </span>
      )}
    </footer>
  );
}
