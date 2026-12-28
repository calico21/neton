import { useEffect, useState } from "react";
import { ChevronRight, Globe2, Radio, RefreshCw, X } from "lucide-react";
import { formatUtcShort } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";

interface TheaterItem {
  theater_id: string;
  name: string;
  countries: string[];
  center: [number, number];
  zoom: number;
  aoi_id: string;
  t_k: string | null;
  level: string;
  horizon_class: string;
  p_calibrated: number;
  total_llr: number;
  warmup_baseline: boolean;
  active_families: string[];
  escalation_families: string[];
  physical_families: string[];
  baseline_days: { air: number; sea: number; target: number };
  top_evidence: { family: string; rule: string; detail: string; llr: number }[];
  engine_version: string;
}

interface TheatersResponse {
  t_k: string;
  count: number;
  theaters: TheaterItem[];
  recent_transitions: {
    theater_id: string;
    theater_name: string;
    from_level: string;
    to_level: string;
    horizon_class: string;
    t_k: string;
    p_calibrated: number;
  }[];
}

function levelColor(level: string): string {
  switch (level) {
    case "L4_CONFIRMED":
      return "#e57379";
    case "L4_UNCORROBORATED":
      return "#dfb05d";
    case "L3_HIGH":
      return "#c93b43";
    case "L2_ELEVATED":
      return "#c78a2e";
    case "L1_WATCH":
      return "#9aa3ae";
    default:
      return "#6f9e7e";
  }
}

interface GlobalWatchlistDrawerProps {
  open: boolean;
  onClose: () => void;
  refreshTick: number;
}

export function GlobalWatchlistDrawer({
  open,
  onClose,
  refreshTick,
}: GlobalWatchlistDrawerProps) {
  const [data, setData] = useState<TheatersResponse | null>(null);
  const [loading, setLoading] = useState(false);

  const tV = useTerminalStore((s) => s.tV);
  const tK = useTerminalStore((s) => s.tK);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const setSelectedAoi = useTerminalStore((s) => s.setSelectedAoi);
  const setGlobalScope = useTerminalStore((s) => s.setGlobalScope);
  const setActivePresetId = useTerminalStore((s) => s.setActivePresetId);
  const setViewState = useTerminalStore((s) => s.setViewState);

  const effectiveTk = lockTk ? tV : tK;

  const load = () => {
    setLoading(true);
    fetch(`/api/iw/theaters?t_k=${encodeURIComponent(effectiveTk)}`)
      .then((r) => (r.ok ? (r.json() as Promise<TheatersResponse>) : null))
      .then((doc) => {
        if (doc) setData(doc);
      })
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    if (!open) return;
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, effectiveTk, refreshTick]);

  if (!open) return null;

  return (
    <aside
      style={{
        position: "absolute",
        top: 0,
        right: 0,
        bottom: 34,
        width: 400,
        maxWidth: "92vw",
        zIndex: 33,
        background: "var(--bg-panel)",
        borderLeft: "1px solid var(--border-subtle)",
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
      }}
    >
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "10px 14px",
          borderBottom: "1px solid var(--border-subtle)",
        }}
      >
        <div>
          <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 13, fontWeight: 600 }}>
            <Globe2 size={14} color="#9aa3ae" />
            Global Watchlist (L0→L4)
          </div>
          <div style={{ fontSize: 11, color: "var(--text-muted)" }}>
            I&W v2.2 · {data?.count ?? 8} strategic theaters · bitemporal
          </div>
        </div>
        <div style={{ display: "flex", gap: 4 }}>
          <button
            type="button"
            className="btn btn-icon btn-xs"
            onClick={load}
            aria-label="Refresh watchlist"
          >
            <RefreshCw size={12} className={loading ? "spin" : ""} />
          </button>
          <button
            type="button"
            className="btn btn-icon btn-xs"
            onClick={onClose}
            aria-label="Close watchlist"
          >
            <X size={14} />
          </button>
        </div>
      </div>

      <div style={{ flex: 1, overflowY: "auto", padding: "10px 14px" }}>
        {(data?.theaters ?? []).map((th) => {
          const col = levelColor(th.level);
          const airPct = Math.min(100, Math.round((th.baseline_days.air / 7) * 100));
          const seaPct = Math.min(100, Math.round((th.baseline_days.sea / 7) * 100));
          return (
            <div
              key={th.theater_id}
              style={{
                borderBottom: "1px solid var(--border-subtle)",
                borderLeft: `2px solid ${col}`,
                padding: "8px 0 8px 10px",
                marginBottom: 8,
              }}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontSize: 12.5, fontWeight: 600, color: "var(--text-primary)" }}>
                    {th.name}
                  </div>
                  <div className="mono" style={{ fontSize: 10, color: col, fontWeight: 600 }}>
                    {th.level}
                    {th.warmup_baseline && (
                      <span style={{ color: "#dfb05d", marginLeft: 6, fontWeight: 500 }}>
                        WARMUP
                      </span>
                    )}
                  </div>
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
                  <span className="mono" style={{ fontSize: 10.5, color: "var(--text-secondary)" }}>
                    {(th.p_calibrated * 100).toFixed(2)}%
                  </span>
                  <button
                    type="button"
                    className="btn btn-icon btn-xs"
                    title={`Fly to ${th.name}`}
                    onClick={() => {
                      setSelectedAoi(th.aoi_id);
                      setGlobalScope(true);
                      setActivePresetId(null);
                      setViewState({
                        latitude: th.center[0],
                        longitude: th.center[1],
                        zoom: th.zoom,
                        minZoom: 0.8,
                        maxZoom: 14,
                      });
                    }}
                  >
                    <ChevronRight size={13} />
                  </button>
                </div>
              </div>

              <div
                className="mono"
                style={{
                  display: "flex",
                  gap: 10,
                  fontSize: 10,
                  color: "var(--text-muted)",
                  marginTop: 5,
                }}
              >
                <span>AIR {th.baseline_days.air.toFixed(1)}/7d ({airPct}%)</span>
                <span>SEA {th.baseline_days.sea.toFixed(1)}/7d ({seaPct}%)</span>
                <span>LLR {th.total_llr.toFixed(2)}</span>
              </div>

              {th.active_families.length > 0 && (
                <div style={{ display: "flex", flexWrap: "wrap", gap: 4, marginTop: 5 }}>
                  {th.active_families.map((f) => (
                    <span
                      key={f}
                      className="mono"
                      style={{
                        fontSize: 9.5,
                        color: "var(--text-secondary)",
                        background: "rgba(255,255,255,0.05)",
                        padding: "1px 5px",
                      }}
                    >
                      {f.replace("F_", "")}
                    </span>
                  ))}
                </div>
              )}

              {th.top_evidence.length > 0 && (
                <div style={{ fontSize: 10.5, color: "var(--text-secondary)", marginTop: 4 }}>
                  {th.top_evidence[0].detail}
                </div>
              )}
            </div>
          );
        })}

        {data && data.recent_transitions.length > 0 && (
          <div style={{ marginTop: 12 }}>
            <div className="eyebrow" style={{ marginBottom: 6, display: "flex", alignItems: "center", gap: 4 }}>
              <Radio size={11} /> Recent L0→L4 Transitions
            </div>
            {data.recent_transitions.slice(0, 8).map((tr, i) => (
              <div
                key={`${tr.theater_id}-${tr.t_k}-${i}`}
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  fontSize: 10.5,
                  borderBottom: "1px solid rgba(255,255,255,0.04)",
                  padding: "3px 0",
                }}
              >
                <span>{tr.theater_name}: {tr.from_level} → {tr.to_level}</span>
                <span className="mono" style={{ color: "var(--text-muted)", fontSize: 9.5 }}>
                  {formatUtcShort(tr.t_k)}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </aside>
  );
}
