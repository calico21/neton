import { useEffect, useState } from "react";
import { ChevronDown, ChevronRight, Globe2, RefreshCw, X } from "lucide-react";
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

interface HotspotItem {
  hotspot_id: string;
  kind: "theater" | "dynamic";
  name: string;
  country_iso2: string | null;
  lat: number;
  lon: number;
  level: string;
  score: number;
  signal_domains: string[];
  event_count: number;
  gpsjam_cells: number;
  mil_aircraft_count: number;
  alert_count: number;
  warmup_baseline: boolean;
  artifact_ids: string[];
}

interface HotspotsResponse {
  t_k: string;
  count: number;
  theater_count: number;
  dynamic_count: number;
  hotspots: HotspotItem[];
}

interface ConclusionItem {
  conclusion_id: string;
  hotspot_id: string | null;
  headline: string;
  confidence_tier: string;
  supporting_signals: { domain: string; detail: string; severity?: number }[];
  contradicting_or_missing_signals: string[];
  linked_entities: { name: string; type: string }[];
  exposed_infrastructure: { name: string; type: string }[];
  verified_claims: {
    extractor: string;
    subject: string;
    predicate: string;
    object: string;
    quote: string;
    artifact_id: string;
  }[];
  downstream_impact_hypothesis: string;
  artifact_ids: string[];
  engine_version: string;
}

interface ConclusionsResponse {
  t_k: string;
  count: number;
  conclusions: ConclusionItem[];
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
  onInspectArtifact?: (sha: string) => void;
}

export function GlobalWatchlistDrawer({
  open,
  onClose,
  refreshTick,
  onInspectArtifact,
}: GlobalWatchlistDrawerProps) {
  const [tab, setTab] = useState<"theaters" | "hotspots" | "conclusions">("theaters");
  const [data, setData] = useState<TheatersResponse | null>(null);
  const [hotspots, setHotspots] = useState<HotspotsResponse | null>(null);
  const [conclusions, setConclusions] = useState<ConclusionsResponse | null>(null);
  const [expandedConc, setExpandedConc] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const tV = useTerminalStore((s) => s.tV);
  const tK = useTerminalStore((s) => s.tK);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const setSelectedAoi = useTerminalStore((s) => s.setSelectedAoi);
  const setGlobalScope = useTerminalStore((s) => s.setGlobalScope);
  const setActivePresetId = useTerminalStore((s) => s.setActivePresetId);
  const setViewState = useTerminalStore((s) => s.setViewState);
  const setSelection = useTerminalStore((s) => s.setSelection);
  const setFocusedAlert = useTerminalStore((s) => s.setFocusedAlert);
  const alertFilter = useTerminalStore((s) => s.alertFilter);
  const setAlertFilter = useTerminalStore((s) => s.setAlertFilter);

  const effectiveTk = lockTk ? tV : tK;

  const load = () => {
    setLoading(true);
    const qs = `t_k=${encodeURIComponent(effectiveTk)}`;
    Promise.all([
      fetch(`/api/iw/theaters?${qs}`).then((r) =>
        r.ok ? (r.json() as Promise<TheatersResponse>) : null
      ),
      fetch(`/api/hotspots?${qs}`).then((r) =>
        r.ok ? (r.json() as Promise<HotspotsResponse>) : null
      ),
      fetch(`/api/conclusions?${qs}`).then((r) =>
        r.ok ? (r.json() as Promise<ConclusionsResponse>) : null
      ),
    ])
      .then(([th, hs, cc]) => {
        if (th) setData(th);
        if (hs) setHotspots(hs);
        if (cc) setConclusions(cc);
      })
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    if (!open) return;
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, effectiveTk, refreshTick]);

  if (!open) return null;

  const flyTo = (lat: number, lon: number, zoom: number, aoiId?: string) => {
    if (aoiId) {
      setSelectedAoi(aoiId);
      setGlobalScope(false);
    } else {
      setGlobalScope(true);
    }
    setActivePresetId(null);
    setViewState({ latitude: lat, longitude: lon, zoom, minZoom: 0.8, maxZoom: 14 });
  };

  return (
    <aside
      style={{
        position: "absolute",
        top: 66,
        right: 16,
        bottom: 64,
        width: 400,
        maxWidth: "calc(100vw - 32px)",
        zIndex: 52,
        background: "var(--bg-panel-glass)",
        backdropFilter: "blur(18px)",
        WebkitBackdropFilter: "blur(18px)",
        border: "1px solid var(--border-default)",
        borderRadius: 8,
        animation: "panelFadeInRight 220ms cubic-bezier(0.22, 1, 0.36, 1) both",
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
          padding: "8px 12px",
          borderBottom: "1px solid var(--border-subtle)",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <Globe2 size={14} color="#9aa3ae" />
          <div>
            <div style={{ fontSize: 12, fontWeight: 600, color: "var(--text-primary)" }}>
              Global Pulse &amp; Conclusions
            </div>
            <div style={{ fontSize: 10, color: "var(--text-muted)" }}>
              I&amp;W v2.2 · {hotspots?.dynamic_count ?? 0} dynamic · {conclusions?.count ?? 0} conclusions
            </div>
          </div>
        </div>
        <div style={{ display: "flex", gap: 4 }}>
          <button
            type="button"
            className="btn btn-xs"
            onClick={load}
            title="Refresh"
            style={{ background: "transparent", border: "1px solid var(--border-subtle)" }}
          >
            <RefreshCw size={11} className={loading ? "spin" : ""} />
          </button>
          <button
            type="button"
            className="btn btn-xs"
            onClick={onClose}
            style={{ background: "transparent", border: "1px solid var(--border-subtle)" }}
          >
            <X size={12} />
          </button>
        </div>
      </div>

      {/* 3-State Progressive Alert Severity Filter */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "6px 12px",
          borderBottom: "1px solid var(--border-subtle)",
        }}
      >
        <span style={{ fontSize: 9.5, color: "var(--text-muted)", fontFamily: "var(--font-mono)" }}>
          MAP FILTER
        </span>
        <div className="alert-filter-strip" role="group" aria-label="Alert severity filter">
          {(
            [
              ["critical", "Critical"],
              ["elevated", "Elevated"],
              ["all", "All (Dots)"],
            ] as const
          ).map(([id, lbl]) => (
            <button
              key={id}
              type="button"
              className={`af-btn ${alertFilter === id ? "active" : ""}`}
              onClick={() => setAlertFilter(id)}
            >
              {lbl}
            </button>
          ))}
        </div>
      </div>

      {/* Flat underline tab strip */}
      <div
        style={{
          display: "flex",
          borderBottom: "1px solid var(--border-subtle)",
          background: "var(--bg-canvas)",
        }}
      >
        {(
          [
            ["theaters", `Theaters (${data?.count ?? 8})`],
            ["hotspots", `Hotspots (${hotspots?.count ?? 0})`],
            ["conclusions", `Conclusions (${conclusions?.count ?? 0})`],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            type="button"
            onClick={() => setTab(id)}
            style={{
              flex: 1,
              padding: "7px 4px",
              fontSize: 10,
              fontWeight: tab === id ? 600 : 400,
              letterSpacing: "0.04em",
              textTransform: "uppercase",
              color: tab === id ? "var(--text-primary)" : "var(--text-muted)",
              background: "transparent",
              border: "none",
              borderBottom:
                tab === id ? "2px solid #e4e7eb" : "2px solid transparent",
              cursor: "pointer",
            }}
          >
            {label}
          </button>
        ))}
      </div>

      <div style={{ flex: 1, overflowY: "auto", padding: "6px 0" }}>
        {tab === "theaters" && (
          <>
            {(data?.theaters ?? []).map((t) => {
              const lc = levelColor(t.level);
              const airPct = Math.min(
                100,
                Math.round(((t.baseline_days?.air ?? 0) / (t.baseline_days?.target || 7)) * 100)
              );
              const seaPct = Math.min(
                100,
                Math.round(((t.baseline_days?.sea ?? 0) / (t.baseline_days?.target || 7)) * 100)
              );
              return (
                <div
                  key={t.theater_id}
                  onClick={() => flyTo(t.center[0], t.center[1], t.zoom, t.aoi_id)}
                  style={{
                    padding: "8px 12px",
                    borderBottom: "1px solid var(--border-subtle)",
                    borderLeft: `2px solid ${lc}`,
                    cursor: "pointer",
                  }}
                >
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                    <span style={{ fontSize: 12, fontWeight: 600, color: "var(--text-primary)" }}>
                      {t.name}
                    </span>
                    <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                      <span
                        style={{
                          fontSize: 10,
                          fontFamily: "var(--font-mono)",
                          color: "var(--text-muted)",
                        }}
                      >
                        {(t.p_calibrated * 100).toFixed(2)}%
                      </span>
                      <ChevronRight size={12} color="#6b7280" />
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: 8, marginTop: 3, alignItems: "center" }}>
                    <span
                      style={{
                        fontSize: 10,
                        fontWeight: 600,
                        color: lc,
                        fontFamily: "var(--font-mono)",
                      }}
                    >
                      {t.level}
                    </span>
                    {t.warmup_baseline && (
                      <span style={{ fontSize: 9, color: "#c78a2e", letterSpacing: "0.06em" }}>
                        WARMUP
                      </span>
                    )}
                    <span style={{ fontSize: 9, color: "var(--text-muted)", fontFamily: "var(--font-mono)" }}>
                      AIR {(t.baseline_days?.air ?? 0).toFixed(1)}/7d ({airPct}%) · SEA{" "}
                      {(t.baseline_days?.sea ?? 0).toFixed(1)}/7d ({seaPct}%) · LLR{" "}
                      {t.total_llr.toFixed(2)}
                    </span>
                  </div>
                  {t.top_evidence?.[0] && (
                    <div style={{ fontSize: 10, color: "var(--text-muted)", marginTop: 3 }}>
                      {t.top_evidence[0].detail}
                    </div>
                  )}
                </div>
              );
            })}
            {data && data.recent_transitions.length > 0 && (
              <div style={{ padding: "8px 12px" }}>
                <div
                  style={{
                    fontSize: 9,
                    textTransform: "uppercase",
                    letterSpacing: "0.08em",
                    color: "var(--text-muted)",
                    marginBottom: 4,
                  }}
                >
                  Recent Transitions
                </div>
                {data.recent_transitions.slice(0, 6).map((tr, idx) => (
                  <div
                    key={`${tr.theater_id}-${idx}`}
                    style={{
                      fontSize: 10,
                      color: "var(--text-secondary)",
                      padding: "2px 0",
                      fontFamily: "var(--font-mono)",
                    }}
                  >
                    {tr.theater_name}: {tr.from_level} → {tr.to_level} ({formatUtcShort(tr.t_k)})
                  </div>
                ))}
              </div>
            )}
          </>
        )}

        {tab === "hotspots" && (
          <>
            {(hotspots?.hotspots ?? []).map((h) => {
              const lc = levelColor(h.level);
              return (
                <div
                  key={h.hotspot_id}
                  onClick={() => {
                    setFocusedAlert(null);
                    setSelection(
                      {
                        kind: "hotspot",
                        data: {
                          ...h,
                          t_k: hotspots?.t_k ?? null,
                          t_v: hotspots?.t_k ?? null,
                          bbox: null,
                        },
                      },
                      false
                    );
                    flyTo(h.lat, h.lon, h.kind === "dynamic" ? 6.0 : 4.5);
                  }}
                  style={{
                    padding: "8px 12px",
                    borderBottom: "1px solid var(--border-subtle)",
                    borderLeft: `2px solid ${h.kind === "dynamic" ? "#c78a2e" : lc}`,
                    cursor: "pointer",
                  }}
                >
                  <div style={{ display: "flex", justifyContent: "space-between", gap: 6 }}>
                    <span style={{ fontSize: 11.5, fontWeight: 600, color: "var(--text-primary)" }}>
                      {h.name}
                    </span>
                    <span
                      style={{
                        fontSize: 9,
                        padding: "1px 4px",
                        border: `1px solid ${h.kind === "dynamic" ? "#c78a2e" : "#2a2f37"}`,
                        color: h.kind === "dynamic" ? "#dfb05d" : "var(--text-muted)",
                        textTransform: "uppercase",
                      }}
                    >
                      {h.kind}
                    </span>
                  </div>
                  <div
                    style={{
                      display: "flex",
                      flexWrap: "wrap",
                      gap: 8,
                      marginTop: 3,
                      fontSize: 9.5,
                      fontFamily: "var(--font-mono)",
                      color: "var(--text-muted)",
                    }}
                  >
                    <span style={{ color: lc }}>{h.level}</span>
                    <span>S={h.score.toFixed(2)}</span>
                    <span>EV={h.event_count}</span>
                    <span>GPS={h.gpsjam_cells}</span>
                    <span>MIL={h.mil_aircraft_count}</span>
                    {h.country_iso2 && <span>{h.country_iso2}</span>}
                  </div>
                </div>
              );
            })}
            {(hotspots?.hotspots ?? []).length === 0 && (
              <div style={{ padding: 14, fontSize: 11, color: "var(--text-muted)" }}>
                No hotspots computed yet at this T_k.
              </div>
            )}
          </>
        )}

        {tab === "conclusions" && (
          <>
            {(conclusions?.conclusions ?? []).map((c) => {
              const isOpen = expandedConc === c.conclusion_id;
              const lc = levelColor(c.confidence_tier);
              return (
                <div
                  key={c.conclusion_id}
                  style={{
                    borderBottom: "1px solid var(--border-subtle)",
                    borderLeft: `2px solid ${lc}`,
                  }}
                >
                  <button
                    type="button"
                    onClick={() => setExpandedConc(isOpen ? null : c.conclusion_id)}
                    style={{
                      width: "100%",
                      textAlign: "left",
                      background: "transparent",
                      border: "none",
                      padding: "8px 12px",
                      cursor: "pointer",
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "flex-start",
                      gap: 6,
                    }}
                  >
                    <div>
                      <div style={{ fontSize: 11.5, fontWeight: 600, color: "var(--text-primary)" }}>
                        {c.headline}
                      </div>
                      <div
                        style={{
                          fontSize: 9.5,
                          color: "var(--text-muted)",
                          marginTop: 2,
                          fontFamily: "var(--font-mono)",
                        }}
                      >
                        <span style={{ color: lc }}>{c.confidence_tier}</span> ·{" "}
                        {c.supporting_signals.length} supporting · {c.verified_claims.length} verified quotes
                      </div>
                    </div>
                    {isOpen ? (
                      <ChevronDown size={13} color="#6b7280" />
                    ) : (
                      <ChevronRight size={13} color="#6b7280" />
                    )}
                  </button>

                  {isOpen && (
                    <div
                      style={{
                        padding: "0 12px 10px 12px",
                        fontSize: 10.5,
                        color: "var(--text-secondary)",
                        display: "flex",
                        flexDirection: "column",
                        gap: 6,
                      }}
                    >
                      <div
                        style={{
                          padding: "5px 7px",
                          background: "var(--bg-canvas)",
                          border: "1px solid var(--border-subtle)",
                          color: "#dfb05d",
                          fontSize: 10,
                        }}
                      >
                        {c.downstream_impact_hypothesis}
                      </div>

                      {c.supporting_signals.length > 0 && (
                        <div>
                          <div style={{ fontSize: 9, color: "var(--text-muted)", textTransform: "uppercase" }}>
                            Supporting Signals
                          </div>
                          {c.supporting_signals.map((s, i) => (
                            <div key={i} style={{ fontSize: 10, paddingTop: 2 }}>
                              • [{s.domain}] {s.detail}
                            </div>
                          ))}
                        </div>
                      )}

                      {c.contradicting_or_missing_signals.length > 0 && (
                        <div>
                          <div style={{ fontSize: 9, color: "var(--text-muted)", textTransform: "uppercase" }}>
                            Missing / Caveats
                          </div>
                          {c.contradicting_or_missing_signals.map((m, i) => (
                            <div key={i} style={{ fontSize: 10, color: "#c78a2e", paddingTop: 2 }}>
                              • {m}
                            </div>
                          ))}
                        </div>
                      )}

                      {c.verified_claims.length > 0 && (
                        <div>
                          <div style={{ fontSize: 9, color: "var(--text-muted)", textTransform: "uppercase" }}>
                            Verbatim Quote-Verified Claims
                          </div>
                          {c.verified_claims.map((vc, i) => (
                            <div
                              key={i}
                              style={{
                                fontSize: 9.5,
                                padding: "3px 6px",
                                marginTop: 3,
                                background: "var(--bg-canvas)",
                                borderLeft: "2px solid #6f9e7e",
                              }}
                            >
                              <div>
                                {vc.subject} → {vc.predicate} → {vc.object}
                              </div>
                              <div style={{ color: "var(--text-muted)", fontStyle: "italic" }}>
                                &ldquo;{vc.quote}&rdquo; ({vc.extractor})
                              </div>
                            </div>
                          ))}
                        </div>
                      )}

                      {c.linked_entities.length > 0 && (
                        <div style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                          Entities: {c.linked_entities.map((e) => e.name).join(" · ")}
                        </div>
                      )}

                      {c.exposed_infrastructure.length > 0 && (
                        <div style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                          Infra: {c.exposed_infrastructure.map((e) => `${e.name} (${e.type})`).join(" · ")}
                        </div>
                      )}

                      {c.artifact_ids.length > 0 && (
                        <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                          {c.artifact_ids.slice(0, 4).map((sha) => (
                            <button
                              key={sha}
                              type="button"
                              onClick={() => onInspectArtifact?.(sha)}
                              style={{
                                fontSize: 9,
                                fontFamily: "var(--font-mono)",
                                background: "transparent",
                                border: "1px solid var(--border-subtle)",
                                color: "var(--text-secondary)",
                                padding: "1px 5px",
                                cursor: "pointer",
                              }}
                            >
                              SHA {sha.slice(0, 8)}
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
            {(conclusions?.conclusions ?? []).length === 0 && (
              <div style={{ padding: 14, fontSize: 11, color: "var(--text-muted)" }}>
                No conclusions generated yet at this T_k.
              </div>
            )}
          </>
        )}
      </div>
    </aside>
  );
}
