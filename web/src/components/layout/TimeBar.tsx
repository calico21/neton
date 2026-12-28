import { useState } from "react";
import {
  Bookmark as BookmarkIcon,
  Lock,
  Pause,
  Play,
  Radio,
  SkipBack,
  SkipForward,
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
  const [bookmarksOpen, setBookmarksOpen] = useState(false);

  const tV = useTerminalStore((s) => s.tV);
  const tK = useTerminalStore((s) => s.tK);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const playing = useTerminalStore((s) => s.playing);
  const trackWindowMin = useTerminalStore((s) => s.trackWindowMin);
  const eventWindowMode = useTerminalStore((s) => s.eventWindowMode);
  const health = useTerminalStore((s) => s.health);
  const viewState = useTerminalStore((s) => s.viewState);
  const workspace = useTerminalStore((s) => s.workspace);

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
  const isHistoricalTk = !Number.isNaN(tkDeltaMin) && tkDeltaMin > 5;

  const bookmarks = health?.timeline_bookmarks ?? [];

  return (
    <footer className="time-bar">
      {bookmarksOpen && (
        <div className="bookmarks-popover">
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              padding: "3px 5px 5px",
              borderBottom: "1px solid var(--border-default)",
            }}
          >
            <span className="eyebrow">Data Bookmarks</span>
            <button
              type="button"
              className="btn btn-xs"
              onClick={() => setBookmarksOpen(false)}
            >
              Close
            </button>
          </div>
          {bookmarks.length === 0 ? (
            <div style={{ padding: 8, color: "var(--text-muted)", fontSize: 10.5 }}>
              No bookmarks reported.
            </div>
          ) : (
            bookmarks.map((bm) => (
              <button
                key={bm.id}
                type="button"
                className="link-item"
                onClick={() => {
                  onJumpBookmark(bm);
                  setBookmarksOpen(false);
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
                  <span className="mono" style={{ fontSize: 9, color: "var(--text-muted)" }}>
                    {bm.aoi_id} · T_v {formatUtcShort(bm.t_v)}
                  </span>
                </div>
              </button>
            ))
          )}
        </div>
      )}

      <div className="time-bar-row">
        <div className="time-field">
          <span className="badge" title="Valid Time — when the event occurred">
            T_v
          </span>
          <button
            type="button"
            className="btn btn-xs btn-icon"
            title="Step -1 hour"
            onClick={() => setTV((p) => stepIso(p, -60))}
          >
            <SkipBack size={10} />
          </button>
          <button type="button" className="btn btn-xs" onClick={() => setTV((p) => stepIso(p, -15))}>
            -15m
          </button>
          <input
            className="time-input"
            aria-label="Valid time UTC ISO"
            value={tV}
            onChange={(e) => setTV(e.target.value)}
          />
          <button type="button" className="btn btn-xs" onClick={() => setTV((p) => stepIso(p, 15))}>
            +15m
          </button>
          <button
            type="button"
            className="btn btn-xs btn-icon"
            title="Step +1 hour"
            onClick={() => setTV((p) => stepIso(p, 60))}
          >
            <SkipForward size={10} />
          </button>
          <button
            type="button"
            className={`btn btn-xs ${playing ? "btn-critical" : "btn-primary"}`}
            onClick={() => setPlaying((p) => !p)}
          >
            {playing ? <Pause size={10} /> : <Play size={10} />}
            {playing ? "Pause" : "Play"}
          </button>
        </div>

        <div className="scrubber-wrap" title="7-day Valid Time scrubber">
          <input
            type="range"
            className="range-slider"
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

        <div className="time-field">
          <span className="badge badge-warn" title="Knowledge Cutoff — ingested_at <= T_k">
            T_k
          </span>
          <input
            className="time-input"
            aria-label="Knowledge cutoff UTC ISO"
            value={effectiveTk}
            disabled={lockTk}
            onChange={(e) => setTK(e.target.value)}
          />
          <button
            type="button"
            className={`btn btn-xs ${lockTk ? "btn-active" : ""}`}
            onClick={() => setLockTk(!lockTk)}
            title="Lock T_k = T_v for strict no-lookahead replay"
          >
            {lockTk ? <Lock size={10} /> : <Unlock size={10} />}
            Lock
          </button>
        </div>

        <button type="button" className="btn btn-xs btn-primary" onClick={onSyncLive}>
          <Radio size={10} />
          Live
        </button>

        <button
          type="button"
          className={`btn btn-xs ${bookmarksOpen ? "btn-active" : ""}`}
          onClick={() => setBookmarksOpen((o) => !o)}
        >
          <BookmarkIcon size={10} />
          Bookmarks
        </button>
      </div>

      <div className="time-bar-row" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
        <div className="time-field">
          <span className="eyebrow" style={{ fontSize: 8.5 }}>
            Tracks
          </span>
          <select
            className="select-compact"
            aria-label="Track window"
            value={trackWindowMin}
            onChange={(e) => setTrackWindowMin(Number(e.target.value))}
          >
            <option value={5}>5m</option>
            <option value={30}>30m</option>
            <option value={60}>1h</option>
            <option value={120}>2h</option>
            <option value={1440}>24h</option>
          </select>
        </div>

        <div className="time-field">
          <span className="eyebrow" style={{ fontSize: 8.5 }}>
            Events
          </span>
          <select
            className="select-compact"
            aria-label="Event window"
            value={eventWindowMode}
            onChange={(e) =>
              setEventWindowMode(e.target.value as "all" | "1" | "7" | "30")
            }
          >
            <option value="all">All ≤ T_v</option>
            <option value="1">24h</option>
            <option value="7">7d</option>
            <option value="30">30d</option>
          </select>
        </div>

        <span className={`badge ${isHistoricalTk ? "badge-warn" : "badge-ok"}`}>
          {isHistoricalTk
            ? `REPLAY · T_k -${tkDeltaMin >= 1440 ? `${Math.round(tkDeltaMin / 1440)}d` : `${tkDeltaMin}m`}`
            : "BITEMPORAL · LATEST T_k"}
        </span>

        <div style={{ display: "flex", alignItems: "center", gap: 3 }}>
          <button
            type="button"
            className="btn btn-xs"
            title="Jump to earliest ingested baseline"
            onClick={() => {
              const t0 = bounds?.min_ingested_at;
              if (t0) {
                setPlaying(false);
                setLockTk(false);
                setTV(t0);
                setTK(t0);
              }
            }}
          >
            Baseline
          </button>
          <button
            type="button"
            className="btn btn-xs"
            title="Jump to EASA CZIB-2026-10 / Cuba theater window"
            onClick={() => {
              setPlaying(false);
              setLockTk(false);
              setTV("2026-12-28T14:30:00Z");
              setTK("2026-12-28T14:40:00Z");
            }}
          >
            CZIB Window
          </button>
          <button
            type="button"
            className="btn btn-xs"
            title="Jump to latest live ingested T_k"
            onClick={onSyncLive}
          >
            Latest
          </button>
        </div>

        <div
          style={{ marginLeft: "auto", display: "flex", alignItems: "center", gap: 10 }}
          className="mono"
        >
          {workspace === "globe" && (
            <>
              <span>
                {viewState.latitude.toFixed(2)}°, {viewState.longitude.toFixed(2)}°
              </span>
              <span>Z{viewState.zoom.toFixed(1)}</span>
            </>
          )}
          <span>{health?.counts.artifacts ?? 0} BRONZE ARTIFACTS</span>
        </div>
      </div>
    </footer>
  );
}
