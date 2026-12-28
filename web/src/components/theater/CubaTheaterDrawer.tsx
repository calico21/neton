import { useEffect, useState } from "react";
import {
  Camera,
  ChevronRight,
  Compass,
  ExternalLink,
  Plane,
  Radio,
  Satellite,
  ShieldAlert,
  Ship,
  X,
} from "lucide-react";
import { CUBA_CHOKEPOINTS, formatUtcShort } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { CubaTheaterResponse } from "../../types/api";

interface CubaTheaterDrawerProps {
  open: boolean;
  onClose: () => void;
  onInspectArtifact: (sha: string) => void;
}

type DrawerTab = "brief" | "matrix" | "compare";

function countdownUtc(iso: string): string {
  const diffMin = Math.round((new Date(iso).getTime() - Date.now()) / 60_000);
  if (Number.isNaN(diffMin)) return "—";
  if (diffMin < 0) return `${Math.abs(diffMin)}m ago`;
  const h = Math.floor(diffMin / 60);
  const m = diffMin % 60;
  return h > 0 ? `in ${h}h ${m}m` : `in ${m}m`;
}

export function CubaTheaterDrawer({
  open,
  onClose,
  onInspectArtifact,
}: CubaTheaterDrawerProps) {
  const [tab, setTab] = useState<DrawerTab>("brief");
  const [data, setData] = useState<CubaTheaterResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [beforeIdx, setBeforeIdx] = useState(1);
  const [afterIdx, setAfterIdx] = useState(0);
  const [wipePct, setWipePct] = useState(50);

  const tV = useTerminalStore((s) => s.tV);
  const tK = useTerminalStore((s) => s.tK);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const setViewState = useTerminalStore((s) => s.setViewState);
  const setActivePresetId = useTerminalStore((s) => s.setActivePresetId);

  const effectiveTk = lockTk ? tV : tK;

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setLoading(true);
    setErr(null);
    fetch(
      `/api/theater/cuba?t_v=${encodeURIComponent(tV)}&t_k=${encodeURIComponent(effectiveTk)}`
    )
      .then((r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json() as Promise<CubaTheaterResponse>;
      })
      .then((doc) => {
        if (!cancelled) {
          setData(doc);
          if (doc.imagery_scenes.length >= 2) {
            setAfterIdx(0);
            setBeforeIdx(1);
          } else {
            setAfterIdx(0);
            setBeforeIdx(0);
          }
        }
      })
      .catch((e: unknown) => {
        if (!cancelled) setErr(e instanceof Error ? e.message : "Failed to load");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, tV, effectiveTk]);

  if (!open) return null;

  const flyTo = (lat: number, lon: number, zoom = 9.2) => {
    setActivePresetId(null);
    setViewState({ latitude: lat, longitude: lon, zoom, minZoom: 0.8, maxZoom: 14 });
  };

  const scenes = data?.imagery_scenes ?? [];
  const afterScene = scenes[afterIdx] ?? null;
  const beforeScene = scenes[beforeIdx] ?? null;

  return (
    <aside
      style={{
        position: "absolute",
        top: 66,
        right: 16,
        bottom: 64,
        width: 396,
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
      {/* Header */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "10px 14px",
          borderBottom: "1px solid var(--border-subtle)",
          flexShrink: 0,
        }}
      >
        <div>
          <div style={{ fontSize: 13, fontWeight: 600, color: "var(--text-primary)" }}>
            Cuba & Caribbean Theater
          </div>
          <div style={{ fontSize: 11, color: "var(--text-muted)" }}>
            Bitemporal readout · MUFH / FL / Oriente
          </div>
        </div>
        <button type="button" className="btn btn-icon btn-xs" onClick={onClose} aria-label="Close Cuba Brief">
          <X size={14} />
        </button>
      </div>

      {/* Underlined Tabs */}
      <div
        style={{
          display: "flex",
          gap: 14,
          padding: "0 14px",
          borderBottom: "1px solid var(--border-subtle)",
          flexShrink: 0,
        }}
      >
        {(
          [
            ["brief", "Brief"],
            ["matrix", `Site Matrix (${data?.site_matrix.length ?? 0})`],
            ["compare", `Imagery (${scenes.length})`],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            type="button"
            onClick={() => setTab(id)}
            style={{
              background: "transparent",
              border: "none",
              borderBottom: tab === id ? "2px solid var(--text-primary)" : "2px solid transparent",
              color: tab === id ? "var(--text-primary)" : "var(--text-muted)",
              fontSize: 12,
              fontWeight: tab === id ? 550 : 450,
              padding: "9px 0",
            }}
          >
            {label}
          </button>
        ))}
      </div>

      {/* Body */}
      <div style={{ flex: 1, overflowY: "auto", padding: "12px 14px" }}>
        {loading && !data && (
          <div style={{ fontSize: 12, color: "var(--text-muted)", padding: "12px 0" }}>
            Loading theater telemetry…
          </div>
        )}
        {err && (
          <div style={{ fontSize: 12, color: "var(--sig-critical-soft)", padding: "8px 0" }}>
            Error loading theater brief: {err}
          </div>
        )}

        {data && tab === "brief" && (
          <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
            {/* EASA CZIB Banner */}
            {data.czib && (
              <div style={{ borderLeft: "2px solid #c93b43", paddingLeft: 10 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12, fontWeight: 600, color: "#e57379" }}>
                  <ShieldAlert size={13} />
                  {data.czib.title}
                </div>
                <div style={{ fontSize: 11.5, color: "var(--text-secondary)", marginTop: 3 }}>
                  {data.czib.summary}
                </div>
                <div style={{ display: "flex", gap: 10, marginTop: 6, fontSize: 11 }}>
                  <button
                    type="button"
                    className="btn btn-xs"
                    style={{ paddingLeft: 0, color: "var(--text-secondary)" }}
                    onClick={() => onInspectArtifact(data.czib!.artifact_id)}
                  >
                    Bronze SHA-256
                  </button>
                  {data.czib.url && (
                    <a
                      href={data.czib.url}
                      target="_blank"
                      rel="noreferrer"
                      style={{ color: "var(--sig-teal-soft)", display: "inline-flex", alignItems: "center", gap: 3, textDecoration: "none" }}
                    >
                      EASA source <ExternalLink size={10} />
                    </a>
                  )}
                </div>
              </div>
            )}

            {/* Quick Chokepoint Jumps */}
            <section>
              <div className="eyebrow" style={{ marginBottom: 6 }}>Chokepoint quick jumps</div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                {CUBA_CHOKEPOINTS.map((cp) => (
                  <button
                    key={cp.label}
                    type="button"
                    className="btn btn-xs"
                    style={{ background: "rgba(255,255,255,0.04)", fontSize: 11 }}
                    onClick={() => flyTo(cp.lat, cp.lon, cp.zoom)}
                  >
                    <Compass size={11} />
                    {cp.label}
                  </button>
                ))}
              </div>
            </section>

            {/* Airspace / MUFH */}
            <section style={{ borderTop: "1px solid var(--border-subtle)", paddingTop: 12 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12, fontWeight: 600, marginBottom: 8 }}>
                <Plane size={13} color="#c78a2e" />
                Airspace & MUFH FIR
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: 8, fontSize: 11.5 }}>
                <div>
                  <div style={{ color: "var(--text-muted)", fontSize: 10.5 }}>Total / Mil</div>
                  <div className="mono" style={{ fontWeight: 600 }}>
                    {data.airspace.total_aircraft} / <span style={{ color: "#dfb05d" }}>{data.airspace.mil_count}</span>
                  </div>
                </div>
                <div>
                  <div style={{ color: "var(--text-muted)", fontSize: 10.5 }}>Tankers / ISR</div>
                  <div className="mono" style={{ fontWeight: 600 }}>
                    {data.airspace.tanker_count} / {data.airspace.isr_count}
                  </div>
                </div>
                <div>
                  <div style={{ color: "var(--text-muted)", fontSize: 10.5 }}>Civil in / out MUFH</div>
                  <div className="mono" style={{ fontWeight: 600 }}>
                    <span style={{ color: data.airspace.civil_inside_mufh > 0 ? "#e57379" : "#6f9e7e" }}>
                      {data.airspace.civil_inside_mufh}
                    </span>{" "}
                    / {data.airspace.civil_outside_mufh}
                  </div>
                </div>
              </div>
              {data.airspace.mil_aircraft.length > 0 && (
                <div style={{ display: "flex", flexWrap: "wrap", gap: 4, marginTop: 8 }}>
                  {data.airspace.mil_aircraft.slice(0, 12).map((ac, i) => (
                    <button
                      key={`${ac.icao24}-${i}`}
                      type="button"
                      className="btn btn-xs mono"
                      style={{
                        fontSize: 10.5,
                        background: ac.is_tanker ? "rgba(199,138,46,0.16)" : "rgba(255,255,255,0.04)",
                        color: ac.is_tanker ? "#dfb05d" : "var(--text-secondary)",
                      }}
                      onClick={() => flyTo(ac.lat, ac.lon, 8.2)}
                    >
                      {ac.callsign?.trim() || ac.icao24} {ac.aircraft_type ? `· ${ac.aircraft_type}` : ""}
                    </button>
                  ))}
                </div>
              )}
            </section>

            {/* Maritime & OFAC */}
            <section style={{ borderTop: "1px solid var(--border-subtle)", paddingTop: 12 }}>
              <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12, fontWeight: 600, marginBottom: 6 }}>
                <Ship size={13} color="#4f8a94" />
                Maritime & OFAC SDN
              </div>
              <div style={{ display: "flex", justifyContent: "space-between", fontSize: 12 }}>
                <span style={{ color: "var(--text-secondary)" }}>Live AIS vessels (theater)</span>
                <span className="mono" style={{ fontWeight: 600, color: "var(--sig-teal-soft)" }}>
                  {data.maritime.ais_vessels}
                </span>
              </div>
              <div style={{ display: "flex", justifyContent: "space-between", fontSize: 12, marginTop: 4 }}>
                <span style={{ color: "var(--text-secondary)" }}>OFAC Cuba/GAESA entries</span>
                <span className="mono" style={{ fontWeight: 600, color: "#e57379" }}>
                  {data.maritime.ofac_cuba_entries} ({data.maritime.ofac_cuba_vessels} vessels)
                </span>
              </div>
            </section>

            {/* Cyber / BGP RIPEstat */}
            <section style={{ borderTop: "1px solid var(--border-subtle)", paddingTop: 12 }}>
              <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>
                Regional BGP Visibility (RIPEstat)
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: "8px 10px" }}>
                {data.cyber.map((c) => (
                  <div key={c.country_code} style={{ borderBottom: "1px solid var(--border-subtle)", paddingBottom: 4 }}>
                    <div style={{ fontSize: 10.5, color: "var(--text-muted)" }}>{c.country_code}</div>
                    <div className="mono" style={{ fontSize: 12, fontWeight: 600, display: "flex", alignItems: "baseline", gap: 5 }}>
                      <span>{c.asns_ris !== null ? Math.round(c.asns_ris) : "—"}</span>
                      {c.delta !== null && (
                        <span style={{ fontSize: 9.5, fontWeight: 500, color: c.delta < 0 ? "#e57379" : c.delta > 0 ? "#6f9e7e" : "var(--text-muted)" }}>
                          {c.delta === 0 ? "±0" : c.delta > 0 ? `+${c.delta}` : `${c.delta}`}
                        </span>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </section>

            {/* Satellite Overpasses + EW */}
            <section style={{ borderTop: "1px solid var(--border-subtle)", paddingTop: 12 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 6 }}>
                <span style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12, fontWeight: 600 }}>
                  <Satellite size={13} color="#b8c0ca" />
                  Next Overpasses (Havana)
                </span>
                <span className="mono" style={{ fontSize: 11, color: "var(--text-muted)" }}>
                  GPSJam {data.ew.gpsjam_cells} · Kp {data.ew.kp_index?.toFixed(1) ?? "—"}
                </span>
              </div>
              <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                {data.overpasses.slice(0, 5).map((op) => (
                  <div
                    key={op.name}
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      fontSize: 11.5,
                      borderBottom: "1px solid rgba(255,255,255,0.04)",
                      paddingBottom: 3,
                    }}
                  >
                    <span style={{ color: "var(--text-primary)" }}>{op.name}</span>
                    <span className="mono" style={{ color: "var(--text-secondary)", fontSize: 10.5 }}>
                      {countdownUtc(op.pass_time)} · {op.distance_km}km
                    </span>
                  </div>
                ))}
              </div>
              <div style={{ fontSize: 10.5, color: "var(--text-muted)", marginTop: 6 }}>
                S-1 latest: {data.s1_latest_note}
              </div>
            </section>

            {/* Live METARs */}
            {data.metars.length > 0 && (
              <section style={{ borderTop: "1px solid var(--border-subtle)", paddingTop: 12 }}>
                <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>
                  Aviation Weather (NOAA METAR)
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                  {data.metars.map((m) => (
                    <div
                      key={m.icao}
                      style={{ fontSize: 11, borderBottom: "1px solid rgba(255,255,255,0.04)", paddingBottom: 3 }}
                    >
                      <div style={{ display: "flex", justifyContent: "space-between" }}>
                        <strong className="mono">{m.icao}</strong>
                        <span className="mono" style={{ color: m.flt_cat === "VFR" ? "#6f9e7e" : "#dfb05d", fontSize: 10.5 }}>
                          {m.flt_cat ?? "OBS"} · vis {m.visib ?? "?"} · {m.wspd_kt ?? "?"}kt
                        </span>
                      </div>
                      <div className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                        {m.raw_ob}
                      </div>
                    </div>
                  ))}
                </div>
              </section>
            )}

            {/* Cameras / SDR Links */}
            {(data.cameras.length > 0 || data.sdr_receivers.length > 0) && (
              <section style={{ borderTop: "1px solid var(--border-subtle)", paddingTop: 12 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 12, fontWeight: 600, marginBottom: 6 }}>
                  <Camera size={13} color="#9aa3ae" />
                  FL511 Cams ({data.cameras.length}) & RF ({data.sdr_receivers.length})
                </div>
                <div style={{ fontSize: 10.5, color: "var(--text-muted)", marginBottom: 6 }}>
                  Metadata & external links only — zero audio/video archiving.
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                  {data.cameras.slice(0, 6).map((c) => (
                    <div key={c.name} style={{ display: "flex", justifyContent: "space-between", fontSize: 11 }}>
                      <button
                        type="button"
                        className="btn btn-xs"
                        style={{ paddingLeft: 0, height: "auto" }}
                        onClick={() => flyTo(c.lat, c.lon, 11)}
                      >
                        {c.name}
                      </button>
                      {c.url && (
                        <a href={c.url} target="_blank" rel="noreferrer" style={{ color: "var(--sig-teal-soft)", textDecoration: "none", display: "inline-flex", alignItems: "center", gap: 2 }}>
                          Open <ExternalLink size={9} />
                        </a>
                      )}
                    </div>
                  ))}
                  {data.sdr_receivers.slice(0, 3).map((s) => (
                    <div key={s.name} style={{ display: "flex", justifyContent: "space-between", fontSize: 11 }}>
                      <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                        <Radio size={10} color="#9aa3ae" /> {s.name}
                      </span>
                      {s.url && (
                        <a href={s.url} target="_blank" rel="noreferrer" style={{ color: "var(--sig-teal-soft)", textDecoration: "none" }}>
                          Rx
                        </a>
                      )}
                    </div>
                  ))}
                </div>
              </section>
            )}

            {/* Recent GDELT */}
            <section style={{ borderTop: "1px solid var(--border-subtle)", paddingTop: 12 }}>
              <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 6 }}>
                Recent GDELT Theater Signals ({data.gdelt_recent.length})
              </div>
              <div style={{ display: "flex", flexDirection: "column", gap: 5 }}>
                {data.gdelt_recent.slice(0, 8).map((g) => (
                  <button
                    key={g.logical_key}
                    type="button"
                    style={{
                      background: "transparent",
                      border: "none",
                      borderBottom: "1px solid rgba(255,255,255,0.04)",
                      padding: "0 0 5px",
                      textAlign: "left",
                      cursor: "pointer",
                    }}
                    onClick={() => {
                      if (g.lat !== null && g.lon !== null) flyTo(g.lat, g.lon, 8.5);
                    }}
                  >
                    <div style={{ fontSize: 11.5, color: "var(--text-primary)" }}>{g.summary}</div>
                    <div className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                      {formatUtcShort(g.event_time)}
                    </div>
                  </button>
                ))}
              </div>
            </section>
          </div>
        )}

        {data && tab === "matrix" && (
          <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
            <div
              style={{
                display: "grid",
                gridTemplateColumns: "1.5fr 36px 34px 38px 42px 24px",
                gap: 4,
                fontSize: 10,
                color: "var(--text-muted)",
                paddingBottom: 6,
                borderBottom: "1px solid var(--border-subtle)",
              }}
            >
              <span>Site</span>
              <span style={{ textAlign: "right" }}>Mil</span>
              <span style={{ textAlign: "right" }}>AIS</span>
              <span style={{ textAlign: "right" }}>News</span>
              <span style={{ textAlign: "right" }}>WX</span>
              <span />
            </div>
            {data.site_matrix.map((s) => (
              <div
                key={s.entity_id}
                style={{
                  display: "grid",
                  gridTemplateColumns: "1.5fr 36px 34px 38px 42px 24px",
                  gap: 4,
                  alignItems: "center",
                  padding: "6px 0",
                  borderBottom: "1px solid rgba(255,255,255,0.05)",
                  fontSize: 11,
                }}
              >
                <div style={{ minWidth: 0 }}>
                  <div style={{ color: "var(--text-primary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                    {s.name}
                  </div>
                  <div style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                    {s.kind}
                    {s.latest_s2_date ? ` · S2 ${s.latest_s2_date}` : ""}
                  </div>
                </div>
                <span className="mono" style={{ textAlign: "right", color: s.near_mil > 0 ? "#dfb05d" : "var(--text-muted)" }}>
                  {s.near_mil}
                </span>
                <span className="mono" style={{ textAlign: "right", color: s.near_ais > 0 ? "var(--sig-teal-soft)" : "var(--text-muted)" }}>
                  {s.near_ais}
                </span>
                <span className="mono" style={{ textAlign: "right", color: s.near_news > 0 ? "var(--text-secondary)" : "var(--text-muted)" }}>
                  {s.near_news}
                </span>
                <span className="mono" style={{ textAlign: "right", fontSize: 10, color: s.flt_cat === "VFR" ? "#6f9e7e" : "var(--text-muted)" }}>
                  {s.flt_cat ?? "—"}
                </span>
                <button
                  type="button"
                  className="btn btn-icon btn-xs"
                  title={`Fly to ${s.name}`}
                  onClick={() => flyTo(s.lat, s.lon, 10.6)}
                >
                  <ChevronRight size={13} />
                </button>
              </div>
            ))}
          </div>
        )}

        {data && tab === "compare" && (
          <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
            {scenes.length === 0 ? (
              <div style={{ fontSize: 12, color: "var(--text-muted)" }}>
                No Sentinel-2 scenes ingested yet for Cuba theater.
              </div>
            ) : scenes.length === 1 ? (
              <div style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                <div style={{ marginBottom: 8 }}>
                  1 scene available — next overpass{" "}
                  {data.overpasses[0] ? countdownUtc(data.overpasses[0].pass_time) : "TBD"}.
                </div>
                <img
                  src={`/api/imagery/${scenes[0].artifact_id}/image?t_k=${encodeURIComponent(effectiveTk)}`}
                  alt={scenes[0].scene_id}
                  style={{ width: "100%", border: "1px solid var(--border-subtle)" }}
                />
                <div className="mono" style={{ fontSize: 10, color: "var(--text-muted)", marginTop: 6 }}>
                  {scenes[0].platform.toUpperCase()} · {formatUtcShort(scenes[0].acquisition_time)} · cloud {scenes[0].cloud_cover_pct?.toFixed(1)}%
                </div>
              </div>
            ) : (
              <>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 8 }}>
                  <label style={{ fontSize: 10.5, color: "var(--text-muted)" }}>
                    Before
                    <select
                      className="select-compact"
                      style={{ width: "100%", marginTop: 3 }}
                      value={beforeIdx}
                      onChange={(e) => setBeforeIdx(Number(e.target.value))}
                    >
                      {scenes.map((sc, i) => (
                        <option key={sc.scene_id} value={i}>
                          {sc.acquisition_time.slice(0, 10)} ({sc.cloud_cover_pct?.toFixed(0)}%)
                        </option>
                      ))}
                    </select>
                  </label>
                  <label style={{ fontSize: 10.5, color: "var(--text-muted)" }}>
                    After
                    <select
                      className="select-compact"
                      style={{ width: "100%", marginTop: 3 }}
                      value={afterIdx}
                      onChange={(e) => setAfterIdx(Number(e.target.value))}
                    >
                      {scenes.map((sc, i) => (
                        <option key={sc.scene_id} value={i}>
                          {sc.acquisition_time.slice(0, 10)} ({sc.cloud_cover_pct?.toFixed(0)}%)
                        </option>
                      ))}
                    </select>
                  </label>
                </div>

                {beforeScene && afterScene && (
                  <div style={{ position: "relative", width: "100%", aspectRatio: "1 / 1", overflow: "hidden", border: "1px solid var(--border-subtle)" }}>
                    <img
                      src={`/api/imagery/${beforeScene.artifact_id}/image?t_k=${encodeURIComponent(effectiveTk)}`}
                      alt="Before scene"
                      style={{ position: "absolute", inset: 0, width: "100%", height: "100%", objectFit: "cover" }}
                    />
                    <img
                      src={`/api/imagery/${afterScene.artifact_id}/image?t_k=${encodeURIComponent(effectiveTk)}`}
                      alt="After scene"
                      style={{
                        position: "absolute",
                        inset: 0,
                        width: "100%",
                        height: "100%",
                        objectFit: "cover",
                        clipPath: `inset(0 ${100 - wipePct}% 0 0)`,
                      }}
                    />
                    <div
                      style={{
                        position: "absolute",
                        top: 0,
                        bottom: 0,
                        left: `${wipePct}%`,
                        width: 2,
                        background: "#eceff3",
                      }}
                    />
                  </div>
                )}

                <input
                  type="range"
                  min={0}
                  max={100}
                  value={wipePct}
                  onChange={(e) => setWipePct(Number(e.target.value))}
                  aria-label="Before and after opacity wipe"
                  style={{ width: "100%" }}
                />

                <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10.5 }} className="mono">
                  <span style={{ color: "var(--text-muted)" }}>
                    Before: {beforeScene?.acquisition_time.slice(0, 10)}
                  </span>
                  <span style={{ color: "var(--text-primary)" }}>
                    After: {afterScene?.acquisition_time.slice(0, 10)}
                  </span>
                </div>
              </>
            )}
          </div>
        )}
      </div>
    </aside>
  );
}
