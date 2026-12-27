import { useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Compass,
  FileCode2,
  Flame,
  Globe2,
  Radio,
  ShieldAlert,
  TrendingUp,
  Zap,
} from "lucide-react";
import { formatCompactNum, formatUtcShort } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { FusionAlert, MarketEodItem, SpaceWeatherPoint } from "../../types/api";

interface SignalsWorkspaceProps {
  onFocusAlert: (al: FusionAlert) => void;
  onInspectArtifact: (sha256: string) => void;
}

type SignalsTab = "overview" | "alerts" | "macro" | "feed";

const FUEL_COLORS = [
  "#38bdf8",
  "#34d399",
  "#fbbf24",
  "#c084fc",
  "#fb923c",
  "#2dd4bf",
  "#f472b6",
  "#94a3b8",
];

function KpChart({ points }: { points: SpaceWeatherPoint[] }) {
  if (points.length === 0) {
    return <div className="empty-state">No NOAA SWPC Kp series at active (T_v, T_k).</div>;
  }
  const w = 640;
  const h = 156;
  const padL = 32;
  const padR = 12;
  const padT = 14;
  const padB = 24;
  const maxKp = Math.max(6.5, ...points.map((p) => p.kp_index + 0.5));
  const x = (i: number) => padL + (i / Math.max(1, points.length - 1)) * (w - padL - padR);
  const y = (kp: number) => padT + (1 - kp / maxKp) * (h - padT - padB);
  const kp5Y = y(5.0);

  const linePath = points
    .map((p, i) => `${i === 0 ? "M" : "L"} ${x(i).toFixed(1)} ${y(p.kp_index).toFixed(1)}`)
    .join(" ");
  const areaPath = `${linePath} L ${x(points.length - 1).toFixed(1)} ${(h - padB).toFixed(1)} L ${x(0).toFixed(1)} ${(h - padB).toFixed(1)} Z`;
  const latest = points[points.length - 1];

  return (
    <svg width="100%" viewBox={`0 0 ${w} ${h}`} style={{ display: "block", overflow: "visible" }}>
      <defs>
        <linearGradient id="kp-grad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#38bdf8" stopOpacity="0.38" />
          <stop offset="100%" stopColor="#38bdf8" stopOpacity="0.02" />
        </linearGradient>
      </defs>

      {[0, 2, 4, 5, 6].map((v) => (
        <g key={v}>
          <line
            x1={padL}
            y1={y(v)}
            x2={w - padR}
            y2={y(v)}
            stroke={v === 5 ? "rgba(244,63,94,0.75)" : "rgba(148,178,214,0.12)"}
            strokeDasharray={v === 5 ? "5 4" : undefined}
            strokeWidth={v === 5 ? 1.4 : 1}
          />
          <text
            x={padL - 6}
            y={y(v) + 3}
            textAnchor="end"
            fontSize="9"
            fontFamily="JetBrains Mono Variable, ui-monospace, monospace"
            fill={v === 5 ? "#fda4af" : "#6c829d"}
          >
            {v}
          </text>
        </g>
      ))}

      <text
        x={w - padR}
        y={kp5Y - 5}
        textAnchor="end"
        fontSize="9"
        fontFamily="JetBrains Mono Variable, ui-monospace, monospace"
        fill="#fda4af"
      >
        Kp ≥ 5.0 · EW Suppression Threshold
      </text>

      <path d={areaPath} fill="url(#kp-grad)" />
      <path d={linePath} fill="none" stroke="#38bdf8" strokeWidth="2" />
      <circle
        cx={x(points.length - 1)}
        cy={y(latest.kp_index)}
        r="4"
        fill={latest.kp_index >= 5 ? "#f43f5e" : "#34d399"}
        stroke="#04070d"
        strokeWidth="1.5"
      />

      <text
        x={padL}
        y={h - 6}
        fontSize="9"
        fontFamily="JetBrains Mono Variable, ui-monospace, monospace"
        fill="#6c829d"
      >
        {points[0].event_time?.slice(5, 10) ?? ""}
      </text>
      <text
        x={w - padR}
        y={h - 6}
        textAnchor="end"
        fontSize="9"
        fontFamily="JetBrains Mono Variable, ui-monospace, monospace"
        fill="#a6b9cf"
      >
        {latest.event_time?.slice(5, 16).replace("T", " ") ?? ""}Z
      </text>
    </svg>
  );
}

function Sparkline({ item }: { item: MarketEodItem }) {
  const vals = item.series.map((s) => s.close);
  if (vals.length < 2) return null;
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const span = max - min || 1;
  const w = 110;
  const h = 30;
  const positive = (item.change_pct ?? 0) >= 0;
  const col = positive ? "#34d399" : "#f43f5e";
  const path = vals
    .map(
      (v, i) =>
        `${i === 0 ? "M" : "L"} ${((i / (vals.length - 1)) * w).toFixed(1)} ${(h - 2 - ((v - min) / span) * (h - 4)).toFixed(1)}`
    )
    .join(" ");
  return (
    <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`}>
      <path d={path} fill="none" stroke={col} strokeWidth="1.6" />
    </svg>
  );
}

export function SignalsWorkspace({ onFocusAlert, onInspectArtifact }: SignalsWorkspaceProps) {
  const [subTab, setSubTab] = useState<SignalsTab>("overview");
  const [sevFilter, setSevFilter] = useState<string>("all");
  const [showSuppressed, setShowSuppressed] = useState(true);
  const [feedDomain, setFeedDomain] = useState<string>("all");

  const alerts = useTerminalStore((s) => s.alerts);
  const macroData = useTerminalStore((s) => s.macroData);
  const extraLayers = useTerminalStore((s) => s.extraLayers);
  const intelFeed = useTerminalStore((s) => s.intelFeed);
  const inspectorOpen = useTerminalStore((s) => s.inspectorOpen);
  const setSelection = useTerminalStore((s) => s.setSelection);
  const setInspectorOpen = useTerminalStore((s) => s.setInspectorOpen);
  const setInspectorTab = useTerminalStore((s) => s.setInspectorTab);

  const filteredAlerts = useMemo(
    () =>
      alerts.filter((a) => {
        if (!showSuppressed && a.suppressed_reason) return false;
        if (sevFilter !== "all" && a.severity !== sevFilter) return false;
        return true;
      }),
    [alerts, sevFilter, showSuppressed]
  );

  const criticalCnt = alerts.filter((a) => a.severity === "critical" && !a.suppressed_reason).length;
  const highCnt = alerts.filter((a) => a.severity === "high" && !a.suppressed_reason).length;
  const suppressedCnt = alerts.filter((a) => a.suppressed_reason).length;
  const latestSwpc =
    macroData?.space_weather_series[macroData.space_weather_series.length - 1] ?? null;

  const feedItems = extraLayers?.feed_items ?? [];
  const feedDomains = useMemo(
    () => Array.from(new Set(feedItems.map((f) => f.domain))).sort(),
    [feedItems]
  );
  const filteredFeed = useMemo(
    () => feedItems.filter((f) => feedDomain === "all" || f.domain === feedDomain),
    [feedItems, feedDomain]
  );

  const openArtifactQuick = (sha: string | null) => {
    if (!sha) return;
    setSelection(null, false);
    setInspectorTab("detail");
    setInspectorOpen(true);
    onInspectArtifact(sha);
  };

  return (
    <div className={`workspace-page ${inspectorOpen ? "inspector-open" : ""}`}>
      {/* Sub-navigation */}
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
        <div className="segmented" style={{ maxWidth: 460 }}>
          {([
            ["overview", "Overview"],
            ["alerts", `Fusion Alerts (${alerts.length})`],
            ["macro", "Macro & Energy"],
            ["feed", `Feed & Cyber (${feedItems.length})`],
          ] as [SignalsTab, string][]).map(([id, lbl]) => (
            <button
              key={id}
              type="button"
              className={`seg-btn ${subTab === id ? "active" : ""}`}
              onClick={() => setSubTab(id)}
            >
              {lbl}
            </button>
          ))}
        </div>
        <span className="badge badge-eod">Read-only intelligence · Zero trading execution</span>
      </div>

      {/* KPI Strip */}
      <div className="kpi-grid">
        <div className="kpi-card glass">
          <span className="eyebrow">Critical Alerts</span>
          <span className="kpi-value" style={{ color: criticalCnt > 0 ? "#f43f5e" : "var(--text-primary)" }}>
            {criticalCnt}
          </span>
          <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>
            OFAC SDN live hits
          </span>
        </div>
        <div className="kpi-card glass">
          <span className="eyebrow">High EW / Anomalies</span>
          <span className="kpi-value" style={{ color: "#fb923c" }}>
            {highCnt}
          </span>
          <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>
            {suppressedCnt} suppressed
          </span>
        </div>
        <div className="kpi-card glass">
          <span className="eyebrow">NOAA SWPC Kp</span>
          <span
            className="kpi-value"
            style={{
              color:
                !latestSwpc ? "var(--text-muted)" : latestSwpc.kp_index >= 5 ? "#f43f5e" : "#34d399",
            }}
          >
            {latestSwpc ? latestSwpc.kp_index.toFixed(2) : "—"}
          </span>
          <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>
            {latestSwpc ? `${latestSwpc.storm_level} · ${latestSwpc.kp_index >= 5 ? "EW Suppressed" : "Quiet"}` : "No SWPC data"}
          </span>
        </div>
        <div className="kpi-card glass">
          <span className="eyebrow">Macro Series</span>
          <span className="kpi-value" style={{ color: "#2dd4bf" }}>
            {macroData?.market_eod.length ?? 0}
          </span>
          <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>
            EOD_DELAYED · {macroData?.cftc_cot.length ?? 0} COT
          </span>
        </div>
        <div className="kpi-card glass">
          <span className="eyebrow">CISA KEV / Cyber</span>
          <span className="kpi-value" style={{ color: "#a78bfa" }}>
            {intelFeed?.advisories.length ?? 0}
          </span>
          <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>
            {macroData?.cyber_outages.length ?? 0} RIPEstat countries
          </span>
        </div>
      </div>

      {/* OVERVIEW / ALERTS: Fusion Alert Triage */}
      {(subTab === "overview" || subTab === "alerts") && (
        <section className="panel-card glass">
          <div className="panel-header">
            <span className="panel-title">
              <AlertTriangle size={15} color="#f43f5e" />
              Cross-Domain Fusion Alerts ({filteredAlerts.length})
            </span>
            <div style={{ display: "flex", gap: 5, flexWrap: "wrap", alignItems: "center" }}>
              {["all", "critical", "high", "medium", "info"].map((sev) => (
                <button
                  key={sev}
                  type="button"
                  className={`btn btn-xs ${sevFilter === sev ? "btn-active" : ""}`}
                  onClick={() => setSevFilter(sev)}
                >
                  {sev}
                </button>
              ))}
              <button
                type="button"
                className={`btn btn-xs ${showSuppressed ? "btn-active" : ""}`}
                onClick={() => setShowSuppressed((v) => !v)}
              >
                Show Suppressed
              </button>
            </div>
          </div>

          {filteredAlerts.length === 0 ? (
            <div className="empty-state">No fusion alerts match current filters or (T_v, T_k).</div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 7 }}>
              {(subTab === "overview" ? filteredAlerts.slice(0, 8) : filteredAlerts).map((al) => {
                const isSingle = al.title.toLowerCase().includes("single-source");
                return (
                  <div
                    key={al.id}
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "flex-start",
                      gap: 12,
                      padding: "10px 12px",
                      borderRadius: "var(--r-sm)",
                      border: `1px solid ${al.severity === "critical" ? "rgba(244,63,94,0.38)" : "var(--border-subtle)"}`,
                      background: al.severity === "critical" ? "rgba(32,10,18,0.48)" : "rgba(6,11,20,0.55)",
                    }}
                  >
                    <div style={{ display: "flex", flexDirection: "column", gap: 4, minWidth: 0 }}>
                      <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                        <span className={`badge badge-${al.severity}`}>
                          {al.severity === "critical" && <ShieldAlert size={10} />}
                          {al.severity} · {Math.round(al.score)}
                        </span>
                        <span className="badge">{al.alert_type}</span>
                        <span className={`badge ${isSingle ? "badge-warn" : "badge-ok"}`}>
                          {isSingle ? "Single-Source" : "Corroborated"}
                        </span>
                        {al.suppressed_reason && (
                          <span className="badge badge-suppressed">
                            SUPPRESSED: {al.suppressed_reason}
                          </span>
                        )}
                      </div>
                      <button
                        type="button"
                        style={{
                          border: "none",
                          background: "transparent",
                          padding: 0,
                          textAlign: "left",
                          fontSize: 13,
                          fontWeight: 600,
                          color: "var(--text-primary)",
                        }}
                        onClick={() => setSelection({ kind: "alert", data: al }, true)}
                      >
                        {al.title}
                      </button>
                      {al.summary && (
                        <div style={{ fontSize: 11.5, color: "var(--text-secondary)" }}>
                          {al.summary}
                        </div>
                      )}
                      <div className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                        {al.h3_r5 ? `H3 ${al.h3_r5} · ` : ""}
                        Ingested {formatUtcShort(al.ingested_at)}
                      </div>
                    </div>

                    <div style={{ display: "flex", gap: 5, flexShrink: 0 }}>
                      {al.lat !== null && al.lon !== null && (
                        <button
                          type="button"
                          className="btn btn-xs btn-primary"
                          onClick={() => onFocusAlert(al)}
                        >
                          <Compass size={11} />
                          Globe
                        </button>
                      )}
                      <button
                        type="button"
                        className="btn btn-xs"
                        onClick={() => setSelection({ kind: "alert", data: al }, true)}
                      >
                        Inspect
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>
      )}

      {/* OVERVIEW / MACRO: Space Weather + EU Energy Grid + EOD_DELAYED Macro + CFTC COT */}
      {(subTab === "overview" || subTab === "macro") && (
        <>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(380px, 1fr))", gap: 14 }}>
            {/* Space Weather Kp Chart */}
            <section className="panel-card glass">
              <div className="panel-header">
                <span className="panel-title">
                  <Radio size={15} color="#c084fc" />
                  NOAA SWPC Geomagnetic Kp-Index
                </span>
                {latestSwpc && (
                  <span className={`badge ${latestSwpc.kp_index >= 5 ? "badge-critical" : "badge-ok"}`}>
                    Kp {latestSwpc.kp_index.toFixed(2)} · {latestSwpc.storm_level}
                  </span>
                )}
              </div>
              <KpChart points={macroData?.space_weather_series ?? []} />
              <div style={{ fontSize: 10.5, color: "var(--text-muted)" }}>
                Solar storms (Kp ≥ 5.0) degrade GNSS receiver lock globally; fusion rules annotate or suppress EW jamming alerts during elevated geomagnetic activity.
              </div>
            </section>

            {/* EU Energy Grid */}
            <section className="panel-card glass">
              <div className="panel-header">
                <span className="panel-title">
                  <Zap size={15} color="#fbbf24" />
                  European Power Grid Mix
                </span>
                <span className="badge">{macroData?.energy_grid.length ?? 0} grids</span>
              </div>
              {(!macroData || macroData.energy_grid.length === 0) ? (
                <div className="empty-state">No grid telemetry at active (T_v, T_k).</div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
                  {macroData.energy_grid.map((eg) => (
                    <div key={`${eg.country_code}-${eg.source_id}`} style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                          <span className="badge badge-cyan">{eg.country_code}</span>
                          <strong style={{ fontSize: 12 }}>{eg.source_id.toUpperCase()}</strong>
                          <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>
                            {formatCompactNum(eg.total)} {eg.unit}
                          </span>
                        </div>
                        <button
                          type="button"
                          className="btn btn-xs btn-icon"
                          title="Inspect Bronze provenance"
                          onClick={() => openArtifactQuick(eg.artifact_id)}
                        >
                          <FileCode2 size={11} />
                        </button>
                      </div>
                      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                        {eg.breakdown.slice(0, 6).map((b, i) => {
                          const pct = eg.total > 0 ? Math.max(0, (b.value / eg.total) * 100) : 0;
                          return (
                            <div key={b.fuel_or_zone} style={{ display: "grid", gridTemplateColumns: "92px 1fr 78px", alignItems: "center", gap: 8, fontSize: 10.5 }}>
                              <span style={{ color: "var(--text-secondary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                                {b.fuel_or_zone}
                              </span>
                              <div style={{ height: 7, borderRadius: 99, background: "rgba(148,178,214,0.1)", overflow: "hidden" }}>
                                <div
                                  style={{
                                    width: `${Math.min(100, pct)}%`,
                                    height: "100%",
                                    borderRadius: 99,
                                    background: FUEL_COLORS[i % FUEL_COLORS.length],
                                  }}
                                />
                              </div>
                              <span className="mono" style={{ textAlign: "right", color: "var(--text-primary)", fontSize: 10 }}>
                                {formatCompactNum(b.value)} {eg.unit}
                              </span>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>
          </div>

          {/* Read-Only EOD_DELAYED Macro Context */}
          <section className="panel-card glass">
            <div className="panel-header">
              <span className="panel-title">
                <TrendingUp size={15} color="#2dd4bf" />
                Supply-Chain &amp; Macro Context
              </span>
              <span className="badge badge-eod">EOD_DELAYED · READ-ONLY CONTEXT</span>
            </div>
            {(!macroData || macroData.market_eod.length === 0) ? (
              <div className="empty-state">No EOD market series at active (T_v, T_k).</div>
            ) : (
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(215px, 1fr))", gap: 10 }}>
                {macroData.market_eod.map((m) => {
                  const pos = (m.change_pct ?? 0) >= 0;
                  return (
                    <div
                      key={m.symbol}
                      style={{
                        padding: "10px 12px",
                        borderRadius: "var(--r-sm)",
                        border: "1px solid var(--border-subtle)",
                        background: "rgba(6, 11, 20, 0.58)",
                        display: "flex",
                        flexDirection: "column",
                        gap: 6,
                      }}
                    >
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                        <strong className="mono" style={{ fontSize: 12.5 }}>{m.symbol}</strong>
                        <span className={`badge ${pos ? "badge-ok" : "badge-critical"}`}>
                          {m.change_pct !== null ? `${pos ? "+" : ""}${m.change_pct.toFixed(2)}%` : "—"}
                        </span>
                      </div>
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-end", gap: 8 }}>
                        <div>
                          <div className="mono" style={{ fontSize: 15, fontWeight: 600 }}>
                            {m.latest_close.toFixed(m.latest_close < 10 ? 3 : 2)}
                          </div>
                          <div className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                            {m.latest_date} · EOD
                          </div>
                        </div>
                        <Sparkline item={m} />
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {/* CFTC COT Positioning Table */}
          {subTab === "macro" && (
            <section className="panel-card glass">
              <div className="panel-header">
                <span className="panel-title">
                  <Activity size={15} color="#38bdf8" />
                  CFTC Commitments of Traders (Top 25 by Open Interest)
                </span>
                <span className="badge">Weekly Public Release</span>
              </div>
              <div style={{ overflowX: "auto", maxHeight: 340 }}>
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Contract</th>
                      <th>Date</th>
                      <th style={{ textAlign: "right" }}>Open Interest</th>
                      <th style={{ textAlign: "right" }}>Net Non-Comm</th>
                      <th style={{ textAlign: "right" }}>Comm Short</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(macroData?.cftc_cot ?? []).map((row) => (
                      <tr key={row.cftc_contract_code}>
                        <td style={{ fontWeight: 500 }}>{row.market_name}</td>
                        <td className="mono" style={{ fontSize: 10.5, color: "var(--text-muted)" }}>{row.report_date}</td>
                        <td className="mono" style={{ textAlign: "right" }}>{formatCompactNum(row.open_interest)}</td>
                        <td
                          className="mono"
                          style={{
                            textAlign: "right",
                            color: row.net_noncomm >= 0 ? "#34d399" : "#fda4af",
                          }}
                        >
                          {row.net_noncomm >= 0 ? "+" : ""}
                          {formatCompactNum(row.net_noncomm)}
                        </td>
                        <td className="mono" style={{ textAlign: "right", color: "var(--text-secondary)" }}>
                          {formatCompactNum(row.comm_short)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
        </>
      )}

      {/* FEED & CYBER */}
      {(subTab === "overview" || subTab === "feed") && (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(360px, 1fr))", gap: 14 }}>
          {/* Unified Feed */}
          <section className="panel-card glass">
            <div className="panel-header">
              <span className="panel-title">
                <Globe2 size={15} color="#38bdf8" />
                Global Intel Feed ({filteredFeed.length})
              </span>
              <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                <button
                  type="button"
                  className={`btn btn-xs ${feedDomain === "all" ? "btn-active" : ""}`}
                  onClick={() => setFeedDomain("all")}
                >
                  all
                </button>
                {feedDomains.map((d) => (
                  <button
                    key={d}
                    type="button"
                    className={`btn btn-xs ${feedDomain === d ? "btn-active" : ""}`}
                    onClick={() => setFeedDomain(d)}
                  >
                    {d}
                  </button>
                ))}
              </div>
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 6, maxHeight: 420, overflowY: "auto" }}>
              {filteredFeed.slice(0, subTab === "overview" ? 12 : 60).map((fi) => (
                <button
                  key={fi.logical_key}
                  type="button"
                  className="link-item"
                  style={{ flexDirection: "column", alignItems: "flex-start", gap: 3 }}
                  onClick={() => setSelection({ kind: "feed_item", data: fi }, true)}
                >
                  <div style={{ display: "flex", justifyContent: "space-between", width: "100%", gap: 6 }}>
                    <span className="badge badge-cyan">{fi.source_id}</span>
                    <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                      {formatUtcShort(fi.source_event_time)}
                    </span>
                  </div>
                  <div style={{ fontSize: 11.5, fontWeight: 500, color: "var(--text-primary)" }}>
                    {fi.title}
                  </div>
                </button>
              ))}
            </div>
          </section>

          {/* RIPEstat / IODA Cyber Outages + CISA KEV */}
          <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <section className="panel-card glass">
              <div className="panel-header">
                <span className="panel-title">
                  <Flame size={15} color="#a78bfa" />
                  RIPEstat / IODA ASN Telemetry
                </span>
                <span className="badge">{macroData?.cyber_outages.length ?? 0} countries</span>
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(110px, 1fr))", gap: 8 }}>
                {(macroData?.cyber_outages ?? []).map((co) => (
                  <div
                    key={`${co.country_code}-${co.metric}`}
                    style={{
                      padding: "8px 10px",
                      borderRadius: "var(--r-sm)",
                      border: "1px solid var(--border-subtle)",
                      background: "rgba(6,11,20,0.58)",
                    }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                      <strong className="mono" style={{ fontSize: 12 }}>{co.country_code}</strong>
                      <span className="badge">{co.severity}</span>
                    </div>
                    <div className="mono" style={{ fontSize: 15, fontWeight: 600, color: "#c4b5fd", marginTop: 4 }}>
                      {Math.round(co.value)}
                    </div>
                    <div className="mono" style={{ fontSize: 9, color: "var(--text-muted)" }}>
                      {co.metric}
                    </div>
                  </div>
                ))}
              </div>
            </section>

            <section className="panel-card glass">
              <div className="panel-header">
                <span className="panel-title">
                  <ShieldAlert size={15} color="#fb923c" />
                  CISA KEV Advisories ({intelFeed?.advisories.length ?? 0})
                </span>
              </div>
              <div style={{ display: "flex", flexDirection: "column", gap: 6, maxHeight: 260, overflowY: "auto" }}>
                {(intelFeed?.advisories ?? []).slice(0, subTab === "overview" ? 6 : 25).map((adv) => (
                  <div
                    key={adv.advisory_id}
                    className="link-item"
                    style={{ flexDirection: "column", alignItems: "flex-start", gap: 2, cursor: "pointer" }}
                    onClick={() => openArtifactQuick(adv.artifact_id)}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", width: "100%", gap: 6 }}>
                      <span className="mono" style={{ fontSize: 10.5, fontWeight: 600, color: "#fdba74" }}>
                        {adv.advisory_id}
                      </span>
                      <span className="badge">{adv.vendor ?? "CISA"}</span>
                    </div>
                    <div style={{ fontSize: 11, color: "var(--text-secondary)" }}>
                      {adv.title}
                    </div>
                  </div>
                ))}
              </div>
            </section>
          </div>
        </div>
      )}
    </div>
  );
}
