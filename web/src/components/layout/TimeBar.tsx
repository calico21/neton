import { useMemo, useState } from "react";
import {
  Bookmark as BookmarkIcon,
  Lock,
  Pause,
  Play,
  SlidersHorizontal,
  StepBack,
  StepForward,
  Unlock,
} from "lucide-react";
import { formatUtcShort, stepIso } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { Bookmark } from "../../types/api";

interface TimeBarProps {
  onJumpBookmark: (bm: Bookmark) => void;
  onSyncLive: () => void;
}

export function TimeBar({ onJumpBookmark, onSyncLive }: TimeBarProps) {
  const [popoverOpen, setPopoverOpen] = useState(false);

  const tV = useTerminalStore((s) => s.tV);
  const tK = useTerminalStore((s) => s.tK);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const playing = useTerminalStore((s) => s.playing);
  const trackWindowMin = useTerminalStore((s) => s.trackWindowMin);
  const eventWindowMode = useTerminalStore((s) => s.eventWindowMode);
  const health = useTerminalStore((s) => s.health);
  const snapshot = useTerminalStore((s) => s.snapshot);
  const alerts = useTerminalStore((s) => s.alerts);
  const viewState = useTerminalStore((s) => s.viewState);

  const setTV = useTerminalStore((s) => s.setTV);
  const setTK = useTerminalStore((s) => s.setTK);
  const setLockTk = useTerminalStore((s) => s.setLockTk);
  const setPlaying = useTerminalStore((s) => s.setPlaying);
  const setTrackWindowMin = useTerminalStore((s) => s.setTrackWindowMin);
  const setEventWindowMode = useTerminalStore((s) => s.setEventWindowMode);

  const effectiveTk = lockTk ? tV : tK;
  const bounds = health?.data_bounds;
  const maxMs = bounds?.max_event_time
    ? new Date(bounds.max_event_time).getTime()
    : Date.now();
  const minMs = maxMs - 7 * 86_400_000;
  const tvMs = new Date(tV).getTime();
  const clampedTvMs = Number.isNaN(tvMs) ? maxMs : Math.min(maxMs, Math.max(minMs, tvMs));
  const sliderPct =
    maxMs > minMs ? Math.round(((clampedTvMs - minMs) / (maxMs - minMs)) * 1000) : 1000;

  const maxIngMs = bounds?.max_ingested_at ? new Date(bounds.max_ingested_at).getTime() : maxMs;
  const tkDeltaMin = Math.round((maxIngMs - new Date(effectiveTk).getTime()) / 60_000);
  const isHistoricalTk = lockTk || (!Number.isNaN(tkDeltaMin) && tkDeltaMin > 5);

  const bookmarks = health?.timeline_bookmarks ?? [];

  // Subtle diamond event markers along the 7-day timeline track (real alerts + events)
  const eventDiamonds = useMemo(() => {
    const span = maxMs - minMs;
    if (span <= 0) return [];
    const bins = new Map<number, { pct: number; critical: boolean; iso: string; title: string }>();

    for (const al of alerts) {
      if (al.suppressed_reason) continue;
      const ms = new Date(al.ingested_at).getTime();
      if (Number.isNaN(ms) || ms < minMs || ms > maxMs) continue;
      const pct = ((ms - minMs) / span) * 100;
      const bucket = Math.round(pct / 3.0);
      const isCrit = al.severity === "critical";
      const prev = bins.get(bucket);
      if (!prev || (isCrit && !prev.critical)) {
        bins.set(bucket, { pct, critical: isCrit, iso: al.ingested_at, title: al.title });
      }
    }

    if (snapshot?.events) {
      for (const ev of snapshot.events) {
        const ms = new Date(ev.event_time).getTime();
        if (Number.isNaN(ms) || ms < minMs || ms > maxMs) continue;
        const pct = ((ms - minMs) / span) * 100;
        const bucket = Math.round(pct / 3.8);
        if (!bins.has(bucket)) {
          bins.set(bucket, {
            pct,
            critical: false,
            iso: ev.event_time,
            title: ev.summary ?? ev.logical_key,
          });
        }
      }
    }

    return Array.from(bins.values()).slice(0, 22);
  }, [alerts, snapshot, minMs, maxMs]);

  return (
    <footer className="floating-time-capsule">
      {popoverOpen && (
        <div className="bookmarks-popover">
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              paddingBottom: 6,
              borderBottom: "1px solid var(--border-default)",
            }}
          >
            <span className="eyebrow">Replay &amp; Bookmarks</span>
            <button type="button" className="btn btn-xs" onClick={() => setPopoverOpen(false)}>
              Close
            </button>
          </div>

          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 6, padding: "6px 0" }}>
            <label style={{ display: "flex", flexDirection: "column", gap: 3 }}>
              <span className="kv-label">T_v (Valid)</span>
              <input
                className="time-input"
                style={{ width: "100%" }}
                value={tV}
                onChange={(e) => setTV(e.target.value)}
              />
            </label>
            <label style={{ display: "flex", flexDirection: "column", gap: 3 }}>
              <span className="kv-label">T_k (Knowledge)</span>
              <input
                className="time-input"
                style={{ width: "100%" }}
                value={effectiveTk}
                disabled={lockTk}
                onChange={(e) => setTK(e.target.value)}
              />
            </label>
          </div>

          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 6,
              paddingBottom: 6,
              borderBottom: "1px solid var(--border-subtle)",
            }}
          >
            <select
              className="select-compact"
              aria-label="Track window"
              value={trackWindowMin}
              onChange={(e) => setTrackWindowMin(Number(e.target.value))}
            >
              <option value={5}>Tracks 5m</option>
              <option value={30}>Tracks 30m</option>
              <option value={60}>Tracks 1h</option>
              <option value={120}>Tracks 2h</option>
              <option value={1440}>Tracks 24h</option>
            </select>
            <select
              className="select-compact"
              aria-label="Event window"
              value={eventWindowMode}
              onChange={(e) => setEventWindowMode(e.target.value as "all" | "1" | "7" | "30")}
            >
              <option value="all">All ≤ T_v</option>
              <option value="1">Events 24h</option>
              <option value="7">Events 7d</option>
              <option value="30">Events 30d</option>
            </select>
            <button
              type="button"
              className={`btn btn-xs ${lockTk ? "btn-active" : ""}`}
              style={{ marginLeft: "auto" }}
              onClick={() => setLockTk(!lockTk)}
            >
              {lockTk ? <Lock size={11} strokeWidth={1.25} /> : <Unlock size={11} strokeWidth={1.25} />}
              {lockTk ? "Locked" : "Lock T_k"}
            </button>
          </div>

          <div
            style={{
              display: "flex",
              flexDirection: "column",
              gap: 1,
              paddingTop: 4,
              maxHeight: 190,
              overflowY: "auto",
            }}
          >
            <span
              className="eyebrow"
              style={{ display: "flex", alignItems: "center", gap: 5, padding: "2px 0 4px" }}
            >
              <BookmarkIcon size={10} strokeWidth={1.25} />
              Bookmarks
            </span>
            {bookmarks.length === 0 ? (
              <span style={{ fontSize: 11, color: "var(--text-muted)", padding: "4px 0" }}>
                No bookmarks reported.
              </span>
            ) : (
              bookmarks.map((bm) => (
                <button
                  key={bm.id}
                  type="button"
                  className="link-item"
                  onClick={() => {
                    onJumpBookmark(bm);
                    setPopoverOpen(false);
                  }}
                >
                  <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
                    <span
                      style={{
                        fontSize: 11,
                        color: "var(--text-primary)",
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {bm.label}
                    </span>
                    <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                      {bm.aoi_id} · {formatUtcShort(bm.t_v)}
                    </span>
                  </div>
                </button>
              ))
            )}
          </div>
        </div>
      )}

      {/* Slim single-row hairline capsule */}
      <div className="capsule-row">
        <div className="capsule-playback">
          <button
            type="button"
            className="capsule-icon-btn"
            aria-label="Step back 15 minutes"
            title="Step -15m"
            onClick={() => setTV((p) => stepIso(p, -15))}
          >
            <StepBack size={12} strokeWidth={1.25} />
          </button>
          <button
            type="button"
            className={`capsule-icon-btn ${playing ? "active" : ""}`}
            aria-label={playing ? "Pause replay" : "Play replay"}
            title={playing ? "Pause" : "Play"}
            onClick={() => setPlaying((p) => !p)}
          >
            {playing ? (
              <Pause size={12} strokeWidth={1.25} />
            ) : (
              <Play size={12} strokeWidth={1.25} />
            )}
          </button>
          <button
            type="button"
            className="capsule-icon-btn"
            aria-label="Step forward 15 minutes"
            title="Step +15m"
            onClick={() => setTV((p) => stepIso(p, 15))}
          >
            <StepForward size={12} strokeWidth={1.25} />
          </button>
          <span className="capsule-tv mono">T_v {formatUtcShort(tV)}</span>
        </div>

        <div className="scrubber-wrap" title="7-day Valid Time (T_v) timeline">
          <div className="scrubber-track-bg">
            {eventDiamonds.map((dm, idx) => (
              <button
                key={`${dm.iso}-${idx}`}
                type="button"
                className={`scrubber-diamond ${dm.critical ? "critical" : ""}`}
                style={{ left: `${dm.pct}%` }}
                title={`${formatUtcShort(dm.iso)} — ${dm.title}`}
                aria-label={`Jump to ${dm.title}`}
                onClick={() => {
                  setPlaying(false);
                  setTV(dm.iso.slice(0, 19) + "Z");
                }}
              />
            ))}
          </div>
          <input
            type="range"
            className="range-slider timeline-slider"
            min={0}
            max={1000}
            value={sliderPct}
            aria-label="Valid time timeline scrubber"
            onChange={(e) => {
              const pct = Number(e.target.value) / 1000;
              const nextIso =
                new Date(minMs + pct * (maxMs - minMs)).toISOString().slice(0, 19) + "Z";
              setTV(nextIso);
            }}
          />
        </div>

        <div className="capsule-right">
          <button
            type="button"
            className="capsule-sync-btn mono"
            onClick={onSyncLive}
            title="Sync T_v and T_k to latest live ingest"
          >
            <span className={isHistoricalTk ? "dot-replay" : "dot-live"} />
            <span>
              {isHistoricalTk
                ? `T_k: -${tkDeltaMin >= 1440 ? `${Math.round(tkDeltaMin / 1440)}d` : `${Math.max(0, tkDeltaMin)}m`}`
                : "LIVE SYNC"}
            </span>
          </button>
          <span className="capsule-coords mono hide-md">
            [{viewState.latitude.toFixed(1)}°, {viewState.longitude.toFixed(1)}°]
          </span>
          <button
            type="button"
            className={`capsule-icon-btn ${popoverOpen ? "active" : ""}`}
            aria-label="Replay controls and bookmarks"
            title="Replay window, lock & bookmarks"
            onClick={() => setPopoverOpen((o) => !o)}
          >
            <SlidersHorizontal size={12} strokeWidth={1.25} />
          </button>
        </div>
      </div>
    </footer>
  );
}
