import { useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Compass,
  FileCode2,
  Flame,
  Globe2,
  Network,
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
  "#9aa3ae",
  "#6f9e7e",
  "#c78a2e",
  "#4f8a94",
  "#b3743a",
  "#b8c0ca",
  "#c93b43",
  "#6b7280",
];

function KpChart({ points }: { points: SpaceWeatherPoint[] }) {
  if (points.length === 0) {
    return <div className="empty-state">No NOAA SWPC Kp series at active (T_v, T_k).</div>;
  }
  const w = 640;
  const h = 152;
  const padL = 30;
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
    <svg width="100%" viewBox={`0 0 ${w} ${h}`} style={{ display: "block" }}>
      {[0, 2, 4, 5, 6].map((v) => (
        <g key={v}>
          <line
            x1={padL}
            y1={y(v)}
            x2={w - padR}
            y2={y(v)}
            stroke={v === 5 ? "#c93b43" : "#1e2329"}
            strokeDasharray={v === 5 ? "4 3" : undefined}
            strokeWidth={v === 5 ? 1.2 : 1}
          />
          <text
            x={padL - 6}
            y={y(v) + 3}
            textAnchor="end"
            fontSize="8.5"
            fontFamily="JetBrains Mono Variable, ui-monospace, monospace"
            fill={v === 5 ? "#e06c73" : "#6b7280"}
          >
            {v}
          </text>
        </g>
      ))}
      <text
        x={w - padR}
        y={kp5Y - 5}
        textAnchor="end"
        fontSize="8.5"
        fontFamily="JetBrains Mono Variable, ui-monospace, monospace"
        fill="#e06c73"
      >
        Kp ≥ 5.0 · EW Suppression Threshold
      </text>
      <path d={areaPath} fill="#9aa3ae" fillOpacity="0.1" />
      <path d={linePath} fill="none" stroke="#b8c0ca" strokeWidth="1.6" />
      <circle
        cx={x(points.length - 1)}
        cy={y(latest.kp_index)}
        r="3.2"
        fill={latest.kp_index >= 5 ? "#c93b43" : "#6f9e7e"}
        stroke="#090b0e"
        strokeWidth="1.2"
      />
      <text x={padL} y={h - 6} fontSize="8.5" fontFamily="JetBrains Mono Variable, ui-monospace, monospace" fill="#6b7280">
        {points[0].event_time?.slice(5, 10) ?? ""}
      </text>
      <text x={w - padR} y={h - 6} textAnchor="end" fontSize="8.5" fontFamily="JetBrains Mono Variable, ui-monospace, monospace" fill="#9aa3ae">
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
  const w = 104;
  const h = 28;
  const col = (item.change_pct ?? 0) >= 0 ? "#6f9e7e" : "#c93b43";
  const path = vals
    .map(
      (v, i) =>
        `${i === 0 ? "M" : "L"} ${((i / (vals.length - 1)) * w).toFixed(1)} ${(h - 2 - ((v - min) / span) * (h - 4)).toFixed(1)}`
    )
    .join(" ");
  return (
    <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`}>
      <path d={path} fill="none" stroke={col} strokeWidth="1.5" />
    </svg>
  );
}

export function SignalsWorkspace({ onFocusAlert, onInspectArtifact }: SignalsWorkspaceProps) {
  const [subTab, setSubTab] = useState<SignalsTab>("overview");
  const [sevFilter, setSevFilter] = useState<string>("all");
  const [versionFilter, setVersionFilter] = useState<"all" | "v2" | "v1">("v2");
  const [showSuppressed, setShowSuppressed] = useState(true);
  const [feedDomain, setFeedDomain] = useState<string>("all");

  const alerts = useTerminalStore((s) => s.alerts);
  const alertMeta = useTerminalStore((s) => s.alertMeta);
  const macroData = useTerminalStore((s) => s.macroData);
  const extraLayers = useTerminalStore((s) => s.extraLayers);
  const intelFeed = useTerminalStore((s) => s.intelFeed);
  const setSelection = useTerminalStore((s) => s.setSelection);
  const setInspectorOpen = useTerminalStore((s) => s.setInspectorOpen);
  const setInspectorTab = useTerminalStore((s) => s.setInspectorTab);
  const setWorkspace = useTerminalStore((s) => s.setWorkspace);

  const filteredAlerts = useMemo(
    () =>
      alerts.filter((a) => {
        if (!showSuppressed && a.suppressed_reason) return false;
        if (sevFilter !== "all" && a.severity !== sevFilter) return false;
        if (versionFilter !== "all" && (a.rule_version ?? "v2") !== versionFilter) return false;
        return true;
      }),
    [alerts, sevFilter, showSuppressed, versionFilter]
  );

  const criticalCnt = alerts.filter((a) => a.severity === "critical" && !a.suppressed_reason).length;
  const suppressedCnt = alerts.filter((a) => a.suppressed_reason).length;
  const latestSwpc =
    macroData?.space_weather_series[macroData.space_weather_series.length - 1] ?? null;

  const feedItems = extraLayers?.feed_items ?? [];
  const feedAnnotations = extraLayers?.feed_annotations ?? {};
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
    <div className="workspace-page">
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 10, flexWrap: "wrap" }}>
        <div className="segmented" style={{ maxWidth: 460 }}>
          {([
            ["overview", "Overview"],
            ["alerts", `Alerts (${alertMeta.activeV2} v2)`],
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

      {/* Hairline KPI Strip */}
      <div className="kpi-grid">
        <div className="kpi-card">
          <span className="eyebrow">Critical (OFAC)</span>
          <span className="kpi-value" style={{ color: criticalCnt > 0 ? "var(--sig-critical-soft)" : "var(--text-primary)" }}>
            {criticalCnt}
          </span>
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            Active AIS matches
          </span>
        </div>
        <div className="kpi-card">
          <span className="eyebrow">Active v2 Alerts</span>
          <span className="kpi-value" style={{ color: "var(--sig-amber-soft)" }}>
            {alertMeta.activeV2}
          </span>
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            {alertMeta.legacyV1} legacy v1 · {suppressedCnt} suppr
          </span>
        </div>
        <div className="kpi-card">
          <span className="eyebrow">NOAA SWPC Kp</span>
          <span className="kpi-value" style={{ color: !latestSwpc ? "var(--text-muted)" : latestSwpc.kp_index >= 5 ? "var(--sig-critical-soft)" : "var(--sig-olive)" }}>
            {latestSwpc ? latestSwpc.kp_index.toFixed(2) : "—"}
          </span>
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            {latestSwpc ? `${latestSwpc.storm_level} · ${latestSwpc.kp_index >= 5 ? "EW Suppressed" : "Quiet"}` : "No SWPC data"}
          </span>
        </div>
        <div className="kpi-card">
          <span className="eyebrow">Macro EOD Series</span>
          <span className="kpi-value" style={{ color: "var(--text-primary)" }}>
            {macroData?.market_eod.length ?? 0}
          </span>
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            EOD_DELAYED · {macroData?.cftc_cot.length ?? 0} COT
          </span>
        </div>
        <div className="kpi-card">
          <span className="eyebrow">CISA KEV / Cyber</span>
          <span className="kpi-value" style={{ color: "var(--text-primary)" }}>
            {intelFeed?.advisories.length ?? 0}
          </span>
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            {macroData?.cyber_outages.length ?? 0} RIPEstat countries
          </span>
        </div>
      </div>

      {/* Fusion Alert Triage */}
      {(subTab === "overview" || subTab === "alerts") && (
        <section className="panel-card">
          <div className="panel-header">
            <span className="panel-title">
              <AlertTriangle size={13} color="#c93b43" />
              Cross-Domain Fusion Alerts ({filteredAlerts.length})
            </span>
            <div style={{ display: "flex", gap: 4, flexWrap: "wrap", alignItems: "center" }}>
              {(["v2", "v1", "all"] as const).map((rv) => (
                <button
                  key={rv}
                  type="button"
                  className={`btn btn-xs ${versionFilter === rv ? "btn-active" : ""}`}
                  onClick={() => setVersionFilter(rv)}
                >
                  {rv === "v2" ? "v2 Active" : rv === "v1" ? "v1 Legacy" : "All"}
                </button>
              ))}
              <span style={{ width: 1, height: 14, background: "var(--border-strong)", margin: "0 2px" }} />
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
                Suppressed
              </button>
            </div>
          </div>

          {filteredAlerts.length === 0 ? (
            <div className="empty-state">No fusion alerts match current filters or (T_v, T_k).</div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column" }}>
              {(subTab === "overview" ? filteredAlerts.slice(0, 8) : filteredAlerts).map((al) => {
                const isSingle = al.title.toLowerCase().includes("single-source");
                return (
                  <div
                    key={al.id}
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "flex-start",
                      gap: 16,
                      padding: "12px 12px",
                      borderBottom: "1px solid var(--border-subtle)",
                      borderLeft: al.severity === "critical" ? "2px solid #d1434b" : "2px solid transparent",
                      background: al.severity === "critical" ? "rgba(209,67,75,0.05)" : "transparent",
                    }}
                  >
                    <div style={{ display: "flex", flexDirection: "column", gap: 4, minWidth: 0 }}>
                      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                        <span className={`badge badge-${al.severity}`}>
                          {al.severity === "critical" && <ShieldAlert size={10} />}
                          {al.severity.charAt(0).toUpperCase() + al.severity.slice(1)} · {Math.round(al.score)}
                        </span>
                        <span style={{ fontSize: 11, color: "var(--text-muted)" }}>
                          {al.rule_version ?? "v2"} · {isSingle ? "Single-source" : "Corroborated"}
                        </span>
                        {al.suppressed_reason && (
                          <span className="badge badge-suppressed">
                            Suppressed: {al.suppressed_reason}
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
                          fontSize: 13.5,
                          fontWeight: 550,
                          letterSpacing: "-0.012em",
                          color: "var(--text-primary)",
                        }}
                        onClick={() => setSelection({ kind: "alert", data: al }, true)}
                      >
                        {al.title}
                      </button>
                      {al.summary && (
                        <div style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                          {al.summary}
                        </div>
                      )}
                      <div className="mono" style={{ fontSize: 10.5, color: "var(--text-muted)" }}>
                        {al.region_label ? `${al.region_label} · ` : ""}
                        {al.h3_r5 ? `${al.h3_r5} · ` : ""}
                        {formatUtcShort(al.ingested_at)}
                      </div>
                    </div>

                    <div style={{ display: "flex", gap: 4, flexShrink: 0 }}>
                      {al.lat !== null && al.lon !== null && (
                        <button
                          type="button"
                          className="btn btn-xs"
                          onClick={() => onFocusAlert(al)}
                        >
                          <Compass size={11} />
                          Globe
                        </button>
                      )}
                      <button
                        type="button"
                        className="btn btn-xs btn-primary"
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

      {/* Space Weather + EU Energy Grid + Macro EOD */}
      {(subTab === "overview" || subTab === "macro") && (
        <>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(380px, 1fr))", gap: 12 }}>
            <section className="panel-card">
              <div className="panel-header">
                <span className="panel-title">
                  <Radio size={13} color="#9aa3ae" />
                  NOAA SWPC Geomagnetic Kp-Index
                </span>
                {latestSwpc && (
                  <span className={`badge ${latestSwpc.kp_index >= 5 ? "badge-critical" : "badge-ok"}`}>
                    Kp {latestSwpc.kp_index.toFixed(2)} · {latestSwpc.storm_level}
                  </span>
                )}
              </div>
              <KpChart points={macroData?.space_weather_series ?? []} />
              <div style={{ fontSize: 10, color: "var(--text-muted)" }}>
                Solar storms (Kp ≥ 5.0) degrade GNSS receiver lock globally; fusion rules suppress false-positive EW alerts during elevated geomagnetic activity.
              </div>
            </section>

            <section className="panel-card">
              <div className="panel-header">
                <span className="panel-title">
                  <Zap size={13} color="#c78a2e" />
                  European Power Grid Mix
                </span>
                <span className="badge">{macroData?.energy_grid.length ?? 0} grids</span>
              </div>
              {!macroData || macroData.energy_grid.length === 0 ? (
                <div className="empty-state">No grid telemetry at active (T_v, T_k).</div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                  {macroData.energy_grid.map((eg) => (
                    <div key={`${eg.country_code}-${eg.source_id}`} style={{ display: "flex", flexDirection: "column", gap: 5 }}>
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                          <span className="badge">{eg.country_code}</span>
                          <strong style={{ fontSize: 11 }}>{eg.source_id.toUpperCase()}</strong>
                          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                            {formatCompactNum(eg.total)} {eg.unit}
                          </span>
                        </div>
                        <button
                          type="button"
                          className="btn btn-xs btn-icon"
                          title="Inspect Bronze provenance"
                          onClick={() => openArtifactQuick(eg.artifact_id)}
                        >
                          <FileCode2 size={10} />
                        </button>
                      </div>
                      <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                        {eg.breakdown.slice(0, 6).map((b, i) => {
                          const pct = eg.total > 0 ? Math.max(0, (b.value / eg.total) * 100) : 0;
                          return (
                            <div key={b.fuel_or_zone} style={{ display: "grid", gridTemplateColumns: "92px 1fr 78px", alignItems: "center", gap: 8, fontSize: 10 }}>
                              <span style={{ color: "var(--text-secondary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                                {b.fuel_or_zone}
                              </span>
                              <div style={{ height: 6, background: "#1b2027", overflow: "hidden" }}>
                                <div style={{ width: `${Math.min(100, pct)}%`, height: "100%", background: FUEL_COLORS[i % FUEL_COLORS.length] }} />
                              </div>
                              <span className="mono" style={{ textAlign: "right", color: "var(--text-primary)", fontSize: 9.5 }}>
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

          <section className="panel-card">
            <div className="panel-header">
              <span className="panel-title">
                <TrendingUp size={13} color="#6f9e7e" />
                Supply-Chain &amp; Macro Context
              </span>
              <span className="badge badge-eod">EOD_DELAYED · READ-ONLY CONTEXT</span>
            </div>
            {!macroData || macroData.market_eod.length === 0 ? (
              <div className="empty-state">No EOD market series at active (T_v, T_k).</div>
            ) : (
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(210px, 1fr))", gap: "14px 20px" }}>
                {macroData.market_eod.map((m) => {
                  const pos = (m.change_pct ?? 0) >= 0;
                  return (
                    <div
                      key={m.symbol}
                      style={{
                        padding: "0 0 12px",
                        borderBottom: "1px solid var(--border-subtle)",
                        display: "flex",
                        flexDirection: "column",
                        gap: 6,
                      }}
                    >
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                        <strong className="mono" style={{ fontSize: 12 }}>{m.symbol}</strong>
                        <span className={`badge ${pos ? "badge-ok" : "badge-critical"}`}>
                          {m.change_pct !== null ? `${pos ? "+" : ""}${m.change_pct.toFixed(2)}%` : "—"}
                        </span>
                      </div>
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-end", gap: 8 }}>
                        <div>
                          <div className="mono" style={{ fontSize: 14, fontWeight: 600 }}>
                            {m.latest_close.toFixed(m.latest_close < 10 ? 3 : 2)}
                          </div>
                          <div className="mono" style={{ fontSize: 9, color: "var(--text-muted)" }}>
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

          {subTab === "macro" && (
            <section className="panel-card">
              <div className="panel-header">
                <span className="panel-title">
                  <Activity size={13} color="#9aa3ae" />
                  CFTC Commitments of Traders (Top 25)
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
                        <td className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>{row.report_date}</td>
                        <td className="mono" style={{ textAlign: "right" }}>{formatCompactNum(row.open_interest)}</td>
                        <td className="mono" style={{ textAlign: "right", color: row.net_noncomm >= 0 ? "#8cc09c" : "#e06c73" }}>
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

      {/* Global Intel Feed (with deterministic news_linker badges!) + Cyber */}
      {(subTab === "overview" || subTab === "feed") && (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(380px, 1fr))", gap: 12 }}>
          <section className="panel-card">
            <div className="panel-header">
              <span className="panel-title">
                <Globe2 size={13} color="#9aa3ae" />
                Global Intel Feed ({filteredFeed.length})
              </span>
              <div style={{ display: "flex", gap: 3, flexWrap: "wrap" }}>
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
            <div style={{ display: "flex", flexDirection: "column", maxHeight: 460, overflowY: "auto" }}>
              {filteredFeed.slice(0, subTab === "overview" ? 14 : 60).map((fi) => {
                const ann = feedAnnotations[fi.logical_key];
                return (
                  <div
                    key={fi.logical_key}
                    style={{
                      padding: "10px 4px",
                      borderBottom: "1px solid var(--border-subtle)",
                      display: "flex",
                      flexDirection: "column",
                      gap: 5,
                    }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6 }}>
                      <span className="badge">{fi.source_id}</span>
                      <div style={{ display: "flex", alignItems: "center", gap: 5 }}>
                        <span className="mono" style={{ fontSize: 9, color: "var(--text-muted)" }}>
                          {formatUtcShort(fi.source_event_time)}
                        </span>
                        <button
                          type="button"
                          className="btn btn-xs btn-icon"
                          title="Open in Link Graph"
                          onClick={() => {
                            setSelection({ kind: "feed_item", data: fi }, true);
                            setWorkspace("graph");
                          }}
                        >
                          <Network size={10} />
                        </button>
                      </div>
                    </div>
                    <button
                      type="button"
                      style={{
                        border: "none",
                        background: "transparent",
                        padding: 0,
                        textAlign: "left",
                        fontSize: 11.5,
                        fontWeight: 500,
                        color: "var(--text-primary)",
                      }}
                      onClick={() => setSelection({ kind: "feed_item", data: fi }, true)}
                    >
                      {fi.title}
                    </button>
                    {ann &&
                      (ann.chokepoints.length > 0 ||
                        ann.linked_entities.length > 0 ||
                        ann.cluster_size > 1) && (
                        <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                          {ann.chokepoints.slice(0, 2).map((cp) => (
                            <span key={cp} className="badge badge-teal">
                              {cp}
                            </span>
                          ))}
                          {ann.linked_entities.slice(0, 2).map((ent) => (
                            <span key={ent} className="badge badge-ok">
                              {ent}
                            </span>
                          ))}
                          {ann.cluster_size > 1 && (
                            <span className="badge badge-warn">
                              Cluster n={ann.cluster_size} · {ann.unique_sources} src
                            </span>
                          )}
                        </div>
                      )}
                  </div>
                );
              })}
            </div>
          </section>

          <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
            <section className="panel-card">
              <div className="panel-header">
                <span className="panel-title">
                  <Flame size={13} color="#c78a2e" />
                  RIPEstat / IODA ASN Telemetry
                </span>
                <span className="badge">{macroData?.cyber_outages.length ?? 0} countries</span>
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(110px, 1fr))", gap: "10px 18px" }}>
                {(macroData?.cyber_outages ?? []).map((co) => (
                  <div
                    key={`${co.country_code}-${co.metric}`}
                    style={{
                      padding: "0 0 10px",
                      borderBottom: "1px solid var(--border-subtle)",
                    }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                      <strong className="mono" style={{ fontSize: 11.5 }}>{co.country_code}</strong>
                      <span className="badge">{co.severity}</span>
                    </div>
                    <div className="mono" style={{ fontSize: 14, fontWeight: 600, color: "var(--text-primary)", marginTop: 3, display: "flex", alignItems: "baseline", gap: 6 }}>
                      <span>{Math.round(co.value)}</span>
                      {co.delta !== null && co.delta !== undefined && (
                        <span
                          style={{
                            fontSize: 10.5,
                            color:
                              co.delta < 0
                                ? "var(--sig-critical-soft)"
                                : co.delta > 0
                                ? "var(--sig-olive)"
                                : "var(--text-muted)",
                          }}
                        >
                          {co.delta === 0 ? "±0" : co.delta > 0 ? `+${co.delta}` : co.delta}
                        </span>
                      )}
                    </div>
                    <div className="mono" style={{ fontSize: 8.5, color: "var(--text-muted)" }}>
                      {co.metric}
                      {co.snapshots && co.snapshots > 1 ? ` · n=${co.snapshots}` : ""}
                    </div>
                  </div>
                ))}
              </div>
            </section>

            <section className="panel-card">
              <div className="panel-header">
                <span className="panel-title">
                  <ShieldAlert size={13} color="#c78a2e" />
                  CISA KEV Advisories ({intelFeed?.advisories.length ?? 0})
                </span>
              </div>
              <div style={{ display: "flex", flexDirection: "column", gap: 4, maxHeight: 260, overflowY: "auto" }}>
                {(intelFeed?.advisories ?? []).slice(0, subTab === "overview" ? 6 : 25).map((adv) => (
                  <button
                    key={adv.advisory_id}
                    type="button"
                    className="link-item"
                    style={{ flexDirection: "column", alignItems: "flex-start", gap: 2 }}
                    onClick={() => openArtifactQuick(adv.artifact_id)}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", width: "100%", gap: 6 }}>
                      <span className="mono" style={{ fontSize: 10, fontWeight: 600, color: "var(--sig-amber-soft)" }}>
                        {adv.advisory_id}
                      </span>
                      <span className="badge">{adv.vendor ?? "CISA"}</span>
                    </div>
                    <div style={{ fontSize: 10.5, color: "var(--text-secondary)" }}>
                      {adv.title}
                    </div>
                  </button>
                ))}
              </div>
            </section>
          </div>
        </div>
      )}
    </div>
  );
}
