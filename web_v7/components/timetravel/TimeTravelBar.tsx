"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Pause, Play, SkipBack } from "lucide-react";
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

const MONTH_SHORT = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

function toMs(iso: string): number {
  const t = new Date(iso).getTime();
  return Number.isNaN(t) ? 0 : t;
}

function formatDayShort(ms: number): string {
  const d = new Date(ms);
  return `${d.getUTCDate()} ${MONTH_SHORT[d.getUTCMonth()]}`;
}

function formatUtcReadout(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "— UTC";
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, "0");
  const day = String(d.getUTCDate()).padStart(2, "0");
  const hh = String(d.getUTCHours()).padStart(2, "0");
  const mm = String(d.getUTCMinutes()).padStart(2, "0");
  return `${y}-${m}-${day} ${hh}:${mm} UTC`;
}

function tickColor(ev: SurpriseEvent): string {
  if (ev.relation === "CONTRADICTS") return "#D66862";
  if (ev.max_abs_surprise >= 2.0) return "#D9A85B";
  if (ev.relation === "CORROBORATES") return "#4CC38A";
  return "rgba(255,255,255,0.42)";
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
  const [playing, setPlaying] = useState(false);
  const [tkOpen, setTkOpen] = useState(false);
  const tkPopoverRef = useRef<HTMLDivElement | null>(null);
  const tkBtnRef = useRef<HTMLButtonElement | null>(null);

  const { vMinMs, vMaxMs, kMinMs, kMaxMs } = useMemo(() => {
    const vMax = toMs(tVMax) || Date.now();
    const kMax = toMs(tKMax) || vMax;

    let vMin = vMax - 6 * 86400 * 1000;
    let kMin = kMax - 6 * 86400 * 1000;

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

  const vPct = ((vCutoffMs - vMinMs) / Math.max(1, vMaxMs - vMinMs)) * 100;
  const kPct = ((kCutoffMs - kMinMs) / Math.max(1, kMaxMs - kMinMs)) * 100;

  // Lightweight playback timer — runs ONLY while playing === true
  const vCutoffRef = useRef(vCutoffMs);
  vCutoffRef.current = vCutoffMs;

  useEffect(() => {
    if (!playing) return;
    const stepMs = Math.max(60_000, Math.round((vMaxMs - vMinMs) / 60));
    const id = window.setInterval(() => {
      const next = vCutoffRef.current + stepMs;
      if (next >= vMaxMs) {
        onChangeTV(new Date(vMaxMs).toISOString());
        setPlaying(false);
      } else {
        onChangeTV(new Date(next).toISOString());
      }
    }, 650);
    return () => window.clearInterval(id);
  }, [playing, vMinMs, vMaxMs, onChangeTV]);

  // Close Tk popover on outside click / Escape
  useEffect(() => {
    if (!tkOpen) return;
    const onDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (
        tkPopoverRef.current?.contains(target) ||
        tkBtnRef.current?.contains(target)
      ) {
        return;
      }
      setTkOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setTkOpen(false);
    };
    window.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [tkOpen]);

  const dateLabels = useMemo(() => {
    const span = Math.max(1, vMaxMs - vMinMs);
    const shortSpan = span < 4 * 86400 * 1000;
    const fracs = [0, 0.25, 0.5, 0.75, 1];
    const fmt = (ms: number) => {
      if (!shortSpan) return formatDayShort(ms);
      const d = new Date(ms);
      if (Number.isNaN(d.getTime())) return "—";
      const hh = String(d.getUTCHours()).padStart(2, "0");
      const mm = String(d.getUTCMinutes()).padStart(2, "0");
      return `${formatDayShort(ms)} ${hh}:${mm}`;
    };
    return fracs.map((f, idx) => ({
      key: idx,
      pct: f * 100,
      label: idx === 4 ? `${formatDayShort(vMaxMs)} (Live)` : fmt(vMinMs + span * f),
    }));
  }, [vMinMs, vMaxMs]);

  const rulerTicks = useMemo(() => {
    const count = 20;
    return Array.from({ length: count + 1 }, (_, i) => ({
      i,
      pct: (i / count) * 100,
      major: i % 5 === 0,
    }));
  }, []);

  const eventTicks = useMemo(() => {
    const span = Math.max(1, vMaxMs - vMinMs);
    return events.map((ev) => ({
      id: ev.event_id,
      pct: Math.max(0, Math.min(100, ((toMs(ev.acquired_at_utc) - vMinMs) / span) * 100)),
      color: tickColor(ev),
    }));
  }, [events, vMinMs, vMaxMs]);

  const handleTogglePlay = () => {
    if (playing) {
      setPlaying(false);
      return;
    }
    if (vCutoffMs >= vMaxMs) {
      onChangeTV(new Date(vMinMs).toISOString());
    }
    setPlaying(true);
  };

  return (
    <footer
      aria-label="Dual-time replay timeline"
      className="neton-glass fixed bottom-[18px] left-1/2 z-30 flex h-[46px] w-[calc(100vw-24px)] -translate-x-1/2 items-center gap-3 rounded-[12px] px-3 sm:px-4 lg:w-[clamp(560px,52vw,760px)]"
    >
      {/* Playback Controls */}
      <div className="flex shrink-0 items-center gap-1">
        <button
          type="button"
          onClick={() => {
            setPlaying(false);
            onChangeTV(new Date(vMinMs).toISOString());
          }}
          aria-label="Jump to start of timeline"
          title="Jump to start"
          className="flex h-7 w-7 items-center justify-center rounded-full text-[#D4D7DC] transition-colors hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
        >
          <SkipBack className="h-3.5 w-3.5" strokeWidth={1.6} />
        </button>
        <button
          type="button"
          onClick={handleTogglePlay}
          aria-label={playing ? "Pause timeline replay" : "Play timeline replay"}
          aria-pressed={playing}
          title={playing ? "Pause" : "Play"}
          className="flex h-7 w-7 items-center justify-center rounded-full text-[#D4D7DC] transition-colors hover:bg-[rgba(255,255,255,0.06)] hover:text-[#F2F4F7]"
        >
          {playing ? (
            <Pause className="h-3.5 w-3.5" strokeWidth={1.7} />
          ) : (
            <Play className="h-3.5 w-3.5 translate-x-[0.5px]" strokeWidth={1.7} />
          )}
        </button>
      </div>

      {/* Tick Ruler + Amber Progress + Thumb */}
      <div className="relative flex min-w-0 flex-1 flex-col justify-center">
        <div className="relative flex h-[22px] items-center">
          {/* Baseline track */}
          <div className="absolute inset-x-0 h-[2px] rounded-full bg-[rgba(255,255,255,0.12)]">
            <div
              className="h-full rounded-full"
              style={{
                width: `${vPct}%`,
                background: "linear-gradient(90deg, rgba(217,168,91,0.32) 0%, #D9A85B 100%)",
              }}
            />
          </div>

          {/* Major & Minor Tick Marks */}
          {rulerTicks.map((t) => (
            <span
              key={t.i}
              aria-hidden="true"
              className="pointer-events-none absolute w-px"
              style={{
                left: `${t.pct}%`,
                height: t.major ? "9px" : "4px",
                top: t.major ? "2px" : "4px",
                backgroundColor: t.major
                  ? "rgba(255,255,255,0.28)"
                  : "rgba(255,255,255,0.16)",
              }}
            />
          ))}

          {/* Real event markers */}
          {eventTicks.map((t) => (
            <span
              key={t.id}
              aria-hidden="true"
              className="pointer-events-none absolute bottom-[2px] h-[3px] w-[3px] -translate-x-1/2 rounded-full opacity-90"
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
            onChange={(e) => {
              setPlaying(false);
              onChangeTV(new Date(Number(e.target.value)).toISOString());
            }}
            aria-label="Valid time T_v scrubber"
            className="neton-timeline-range relative z-10 h-[22px] w-full"
          />
        </div>

        {/* 5 trailing date labels */}
        <div
          aria-hidden="true"
          className="pointer-events-none hidden items-center justify-between text-[9.5px] leading-none tabular-nums text-[#8E949E] sm:flex"
        >
          {dateLabels.map((d) => (
            <span
              key={d.key}
              className={d.key === 4 && liveMode ? "text-[#F2F4F7]" : ""}
            >
              {d.label}
            </span>
          ))}
        </div>
      </div>

      {/* Right Readout + T_k Popover Trigger */}
      <div className="relative flex shrink-0 items-center gap-2">
        <span className="whitespace-nowrap text-[11px] tabular-nums text-[#F2F4F7] sm:text-[11.5px]">
          <span className="text-[#8E949E]">Tᵥ: </span>
          <span className="hidden sm:inline">{formatUtcReadout(tVCutoff || tVMax)}</span>
          <span className="sm:hidden">
            {formatUtcReadout(tVCutoff || tVMax).slice(11)}
          </span>
        </span>

        <button
          ref={tkBtnRef}
          type="button"
          aria-expanded={tkOpen}
          aria-haspopup="dialog"
          onClick={() => setTkOpen((v) => !v)}
          title={
            lookaheadFlag
              ? "Valid time exceeds Knowledge time; queries enforce ingested_at <= T_k first."
              : "Adjust Knowledge time T_k independently"
          }
          className={`ml-1.5 mr-0.5 flex h-[24px] shrink-0 items-center gap-1 rounded-[6px] border px-2 text-[10.5px] font-medium tabular-nums transition-colors ${
            lookaheadFlag || tkOpen
              ? "border-[rgba(217,168,91,0.55)] bg-[rgba(217,168,91,0.16)] text-[#E6BE7A]"
              : "border-[rgba(255,255,255,0.10)] bg-[rgba(255,255,255,0.03)] text-[#8E949E] hover:border-[rgba(255,255,255,0.20)] hover:text-[#F2F4F7]"
          }`}
        >
          <span>Tₖ</span>
        </button>

        {tkOpen && (
          <div
            ref={tkPopoverRef}
            role="dialog"
            aria-label="Knowledge time T_k controls"
            className="neton-glass-popover absolute bottom-[40px] right-0 z-40 w-[268px] rounded-[12px] p-3.5 text-[#F2F4F7]"
          >
            <div className="mb-2 flex items-center justify-between gap-2">
              <span className="text-[11.5px] font-medium text-[#F2F4F7]">
                Knowledge Time (Tₖ)
              </span>
              <button
                type="button"
                onClick={() => {
                  setPlaying(false);
                  if (!liveMode) onToggleLive();
                  else onChangeTK(new Date(kMaxMs).toISOString());
                  setTkOpen(false);
                }}
                className="rounded-full border border-[rgba(255,255,255,0.12)] bg-[rgba(255,255,255,0.04)] px-2 py-0.5 text-[10.5px] font-medium text-[#4CC38A] transition-colors hover:bg-[rgba(255,255,255,0.09)]"
              >
                Live
              </button>
            </div>

            <div className="relative flex h-[22px] items-center">
              <div className="absolute inset-x-0 h-[2px] rounded-full bg-[rgba(255,255,255,0.12)]">
                <div
                  className="h-full rounded-full"
                  style={{
                    width: `${kPct}%`,
                    backgroundColor: "#D9A85B",
                  }}
                />
              </div>
              <input
                type="range"
                min={kMinMs}
                max={kMaxMs}
                step={1000}
                value={kCutoffMs}
                onChange={(e) => {
                  setPlaying(false);
                  onChangeTK(new Date(Number(e.target.value)).toISOString());
                }}
                aria-label="Knowledge time T_k scrubber"
                className="neton-timeline-range relative z-10 h-[22px] w-full"
              />
            </div>

            <div className="mt-1.5 flex items-center justify-between text-[10.5px] tabular-nums text-[#8E949E]">
              <span>Cutoff</span>
              <span className="text-[#F2F4F7]">
                {formatUtcReadout(tKCutoff || tKMax)}
              </span>
            </div>

            {lookaheadFlag && (
              <div className="mt-2 rounded-[6px] border border-[rgba(217,168,91,0.35)] bg-[rgba(217,168,91,0.10)] px-2 py-1 text-[10.5px] leading-snug text-[#E6BE7A]">
                Tᵥ &gt; Tₖ active — bitemporal filter enforces ingested_at ≤ Tₖ first.
              </div>
            )}
          </div>
        )}
      </div>
    </footer>
  );
}
