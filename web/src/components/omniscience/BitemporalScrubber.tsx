import { Clock, RotateCcw } from "lucide-react";

interface BitemporalScrubberProps {
  tV: string;
  tK: string;
  onChange: (nextTv: string, nextTk: string) => void;
  wsStatus: "connecting" | "live" | "offline";
  counts?: {
    entities: number;
    assertions: number;
    posteriors: number;
    sar_dark_vessels: number;
    recent_events: number;
  };
}

function toLocalInputValue(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toISOString().slice(0, 16);
}

function fromUtcInputValue(val: string, fallback: string): string {
  if (!val) return fallback;
  const iso = `${val}:00Z`;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return fallback;
  return d.toISOString();
}

export function BitemporalScrubber({
  tV,
  tK,
  onChange,
  wsStatus,
  counts,
}: BitemporalScrubberProps) {
  const applyPreset = (offsetHours: number) => {
    const dt = new Date(Date.now() - offsetHours * 3600_000).toISOString();
    onChange(dt, dt);
  };

  const lockColor =
    wsStatus === "live"
      ? "#4ade80"
      : wsStatus === "connecting"
        ? "var(--sig-amber-soft)"
        : "var(--sig-critical-soft)";

  return (
    <div
      style={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 10,
        padding: "8px 14px",
        background: "var(--bg-panel-glass)",
        borderBottom: "1px solid var(--border-default)",
        backdropFilter: "blur(14px)",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          <span
            style={{
              width: 7,
              height: 7,
              borderRadius: "50%",
              background: lockColor,
              boxShadow: wsStatus === "live" ? "0 0 8px rgba(74,222,128,0.6)" : "none",
            }}
          />
          <span
            className="mono"
            style={{
              fontSize: 10,
              letterSpacing: "0.08em",
              color: "var(--text-primary)",
              fontWeight: 600,
            }}
          >
            OMNISCIENCE v4
          </span>
          <span
            className="mono"
            style={{
              fontSize: 10,
              color: "var(--text-muted)",
              textTransform: "uppercase",
            }}
          >
            WS:{wsStatus}
          </span>
        </div>

        {counts && (
          <div
            className="mono"
            style={{
              display: "flex",
              alignItems: "center",
              gap: 10,
              fontSize: 10,
              color: "var(--text-secondary)",
              borderLeft: "1px solid var(--border-subtle)",
              paddingLeft: 10,
            }}
          >
            <span>ENT {counts.entities}</span>
            <span>ASRT {counts.assertions}</span>
            <span>SAR {counts.sar_dark_vessels}</span>
            <span>EVT {counts.recent_events}</span>
          </div>
        )}
      </div>

      <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10 }}>
        <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 10 }}>
          <Clock size={11} color="var(--text-muted)" />
          <span className="mono" style={{ color: "var(--text-muted)" }}>
            T_v VALID
          </span>
          <input
            type="datetime-local"
            className="mono"
            value={toLocalInputValue(tV)}
            onChange={(e) => onChange(fromUtcInputValue(e.target.value, tV), tK)}
            style={{
              background: "var(--bg-input)",
              border: "1px solid var(--border-default)",
              borderRadius: 4,
              padding: "3px 6px",
              fontSize: 10.5,
              color: "var(--text-primary)",
            }}
          />
        </label>

        <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 10 }}>
          <span className="mono" style={{ color: "var(--sig-amber-soft)" }}>
            T_k KNOWN
          </span>
          <input
            type="datetime-local"
            className="mono"
            value={toLocalInputValue(tK)}
            onChange={(e) => onChange(tV, fromUtcInputValue(e.target.value, tK))}
            style={{
              background: "var(--bg-input)",
              border: "1px solid rgba(224,178,98,0.35)",
              borderRadius: 4,
              padding: "3px 6px",
              fontSize: 10.5,
              color: "var(--text-primary)",
            }}
          />
        </label>

        <div style={{ display: "flex", alignItems: "center", gap: 4 }}>
          {[
            { label: "LIVE", hours: 0 },
            { label: "T-24H", hours: 24 },
            { label: "T-7D", hours: 168 },
          ].map((preset) => (
            <button
              key={preset.label}
              type="button"
              onClick={() => applyPreset(preset.hours)}
              className="mono"
              style={{
                background: "var(--bg-hover)",
                border: "1px solid var(--border-default)",
                borderRadius: 4,
                padding: "3px 7px",
                fontSize: 10,
                color: "var(--text-secondary)",
              }}
            >
              {preset.hours === 0 ? (
                <span style={{ display: "inline-flex", alignItems: "center", gap: 3 }}>
                  <RotateCcw size={9} /> {preset.label}
                </span>
              ) : (
                preset.label
              )}
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
