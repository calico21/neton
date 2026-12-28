import { useMemo } from "react";
import { ArrowUpRight, X } from "lucide-react";
import {
  deadReckon,
  formatAgeLabel,
  KTS_TO_MS,
  MAX_AIR_EXTRAP_SEC,
  MAX_SEA_EXTRAP_SEC,
} from "../../lib/motion";
import { formatFlightLevel, formatUtcShort } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { FusionAlert, Selection, VerdictItem } from "../../types/api";

interface TargetDossierCardProps {
  onFocusAlert: (al: FusionAlert) => void;
  onInspectArtifact: (sha256: string) => void;
  onOpenWatchlist: () => void;
}

type AccentTone = "critical" | "watch" | "neutral";

function toneColor(tone: AccentTone): string {
  if (tone === "critical") return "#D13D45";
  if (tone === "watch") return "#C78A2E";
  return "#7A8494";
}

function tierFromLevel(level: string | null | undefined): AccentTone {
  const up = (level ?? "").toUpperCase();
  if (
    up === "CRITICAL" ||
    up === "L4_CONFIRMED" ||
    up.includes("OFAC") ||
    up.includes("SANCTION")
  ) {
    return "critical";
  }
  if (
    up === "HIGH" ||
    up === "L3_HIGH" ||
    up === "L2_ELEVATED" ||
    up === "L4_UNCORROBORATED" ||
    up.includes("EW")
  ) {
    return "watch";
  }
  return "neutral";
}

function extractSha(sel: Selection): string | null {
  const d = sel.data as unknown as Record<string, unknown>;
  if (typeof d.artifact_id === "string" && d.artifact_id.length >= 16) return d.artifact_id;
  if (sel.kind === "alert" && sel.data.evidence) {
    const ev = sel.data.evidence;
    if (typeof ev.ais_artifact === "string") return ev.ais_artifact;
    if (typeof ev.sanction_artifact === "string") return ev.sanction_artifact;
    if (typeof ev.artifact_id === "string") return ev.artifact_id;
  }
  if (sel.kind === "hotspot" && sel.data.artifact_ids.length > 0) {
    return sel.data.artifact_ids[0];
  }
  return null;
}

function MiniSparkline({ values, color }: { values: number[]; color: string }) {
  if (values.length < 2) return null;
  const max = Math.max(...values, 1);
  const min = Math.min(...values, 0);
  const range = Math.max(1, max - min);
  const w = 64;
  const h = 18;
  const pts = values
    .map((v, i) => {
      const x = (i / (values.length - 1)) * w;
      const y = h - 2 - ((v - min) / range) * (h - 4);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
  const lastX = w;
  const lastY = h - 2 - ((values[values.length - 1] - min) / range) * (h - 4);

  return (
    <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`} className="dossier-sparkline" aria-hidden="true">
      <polyline
        fill="none"
        stroke={color}
        strokeWidth="1.25"
        strokeLinecap="round"
        strokeLinejoin="round"
        points={pts}
        opacity="0.88"
      />
      <circle cx={lastX} cy={lastY} r="1.8" fill={color} />
    </svg>
  );
}

export function TargetDossierCard({
  onFocusAlert,
  onInspectArtifact,
  onOpenWatchlist,
}: TargetDossierCardProps) {
  const selection = useTerminalStore((s) => s.selection);
  const focusedAlert = useTerminalStore((s) => s.focusedAlert);
  const alerts = useTerminalStore((s) => s.alerts);
  const graphData = useTerminalStore((s) => s.graphData);
  const conclusions = useTerminalStore((s) => s.conclusions);
  const verdicts = useTerminalStore((s) => s.verdicts);
  const dossierDismissed = useTerminalStore((s) => s.dossierDismissed);
  const inspectorOpen = useTerminalStore((s) => s.inspectorOpen);
  const watchlistOpen = useTerminalStore((s) => s.watchlistOpen);
  const layerDockOpen = useTerminalStore((s) => s.layerDockOpen);
  const liveClockMs = useTerminalStore((s) => s.liveClockMs);
  const tV = useTerminalStore((s) => s.tV);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const playing = useTerminalStore((s) => s.playing);
  const livePush = useTerminalStore((s) => s.livePush);

  const setDossierDismissed = useTerminalStore((s) => s.setDossierDismissed);
  const setSelection = useTerminalStore((s) => s.setSelection);
  const setFocusedAlert = useTerminalStore((s) => s.setFocusedAlert);
  const setInspectorOpen = useTerminalStore((s) => s.setInspectorOpen);
  const setInspectorTab = useTerminalStore((s) => s.setInspectorTab);
  const flyTo = useTerminalStore((s) => s.flyTo);

  // Only surface automatically for an un-suppressed CRITICAL / L4 / OFAC alert
  const autoAlert = useMemo<FusionAlert | null>(() => {
    if (selection || focusedAlert || dossierDismissed) return null;
    return (
      alerts.find(
        (a) =>
          !a.suppressed_reason &&
          (a.severity === "critical" ||
            a.alert_type === "sanctioned_or_dark_vessel" ||
            a.title.toUpperCase().includes("OFAC"))
      ) ?? null
    );
  }, [selection, focusedAlert, dossierDismissed, alerts]);

  const activeSel = useMemo<Selection | null>(() => {
    if (focusedAlert) return { kind: "alert", data: focusedAlert };
    if (selection) return selection;
    if (autoAlert) return { kind: "alert", data: autoAlert };
    return null;
  }, [focusedAlert, selection, autoAlert]);

  const isAutoMode = !selection && !focusedAlert && autoAlert !== null;

  const motionRefMs = useMemo(() => {
    if (!lockTk && !playing && livePush) return liveClockMs;
    const ms = new Date(tV).getTime();
    return Number.isNaN(ms) ? liveClockMs : ms;
  }, [lockTk, playing, livePush, liveClockMs, tV]);

  // Real score trajectory derived from active un-suppressed alerts sorted chronologically
  const alertSparkValues = useMemo(() => {
    const active = alerts
      .filter((a) => !a.suppressed_reason)
      .slice()
      .sort((a, b) => new Date(a.ingested_at).getTime() - new Date(b.ingested_at).getTime())
      .slice(-10)
      .map((a) => a.score);
    return active.length >= 2 ? active : [];
  }, [alerts]);

  const model = useMemo(() => {
    if (!activeSel) return null;

    let statusTag = "";
    let title = "";
    let tone: AccentTone = "neutral";
    let confidencePct: number | null = null;
    let sourceLine = "";
    let rows: { label: string; value: string }[] = [];
    let lat: number | null = null;
    let lon: number | null = null;
    let matchNodeIds: string[] = [];

    switch (activeSel.kind) {
      case "alert": {
        const a = activeSel.data;
        tone = a.alert_type === "sanctioned_or_dark_vessel" ? "critical" : tierFromLevel(a.severity);
        statusTag =
          tone === "critical" ? "CRITICAL · L4" : tone === "watch" ? "WATCH · ELEVATED" : "NOTICE";
        title = a.title;
        confidencePct = Math.max(0, Math.min(100, Math.round(a.score)));
        sourceLine = `${a.alert_type.replaceAll("_", " ").toUpperCase()}`;
        lat = a.lat;
        lon = a.lon;
        const mmsi = a.evidence?.mmsi ? `MMSI ${String(a.evidence.mmsi)}` : null;
        rows = [
          { label: "EVENT", value: a.alert_type.replaceAll("_", " ") },
          {
            label: "COORDS",
            value:
              a.lat !== null && a.lon !== null
                ? `${a.lat.toFixed(4)}°, ${a.lon.toFixed(4)}°`
                : "Global / Non-point",
          },
          { label: "VESSEL", value: mmsi ?? (a.region_label ?? "—") },
          { label: "AIRSPACE", value: a.aoi_id ? a.aoi_id.replaceAll("_", " ").toUpperCase() : "MONITORED" },
          { label: "VERIFICATION", value: `SHA-256 · ${formatUtcShort(a.ingested_at)}` },
        ];
        matchNodeIds = [`alert:${a.id}`];
        break;
      }
      case "hotspot": {
        const h = activeSel.data;
        tone = tierFromLevel(h.level);
        statusTag = h.level.replaceAll("_", " ");
        title = h.name;
        confidencePct = Math.max(0, Math.min(100, Math.round(h.score)));
        sourceLine = h.signal_domains.slice(0, 3).join(" / ").toUpperCase() || "MULTI-DOMAIN";
        lat = h.lat;
        lon = h.lon;
        const conc = conclusions.find((c) => c.hotspot_id === h.hotspot_id);
        const topEnt = conc?.linked_entities?.[0]?.name ?? conc?.exposed_infrastructure?.[0]?.name ?? "—";
        rows = [
          { label: "EVENT", value: `${h.event_count} events · ${h.alert_count} alerts` },
          { label: "COORDS", value: `${h.lat.toFixed(4)}°, ${h.lon.toFixed(4)}°` },
          { label: "VESSEL", value: topEnt },
          { label: "AIRSPACE", value: `${h.mil_aircraft_count} MIL · ${h.gpsjam_cells} EW` },
          { label: "VERIFICATION", value: `SHA-256 · ${h.artifact_ids.length} sources` },
        ];
        break;
      }
      case "track": {
        const tr = activeSel.data;
        const spdMs = tr.kind === "aircraft" ? tr.velocity : tr.velocity * KTS_TO_MS;
        const maxSec = tr.kind === "aircraft" ? MAX_AIR_EXTRAP_SEC : MAX_SEA_EXTRAP_SEC;
        const dr = deadReckon(tr.lat, tr.lon, tr.heading_deg, spdMs, tr.event_time, motionRefMs, maxSec);
        tone = "neutral";
        statusTag = tr.kind === "vessel" ? "AIS LIVE" : "OPENSKY";
        title = `${tr.label}`;
        sourceLine = tr.dataset.toUpperCase();
        lat = tr.lat;
        lon = tr.lon;
        rows = [
          {
            label: "EVENT",
            value:
              tr.kind === "aircraft"
                ? `${Math.round(tr.velocity * 1.94384)} kt · hdg ${Math.round(tr.heading_deg)}°`
                : `${tr.velocity.toFixed(1)} kn · hdg ${Math.round(tr.heading_deg)}°`,
          },
          { label: "COORDS", value: `${tr.lat.toFixed(4)}°, ${tr.lon.toFixed(4)}°` },
          { label: "VESSEL", value: `${tr.track_id}` },
          { label: "AIRSPACE", value: tr.kind === "aircraft" ? formatFlightLevel(tr.altitude_m) : "SURFACE" },
          { label: "VERIFICATION", value: formatAgeLabel(dr) },
        ];
        matchNodeIds = [tr.kind === "vessel" ? `vessel:${tr.track_id}` : `track:${tr.track_id}`];
        break;
      }
      case "adsb": {
        const a = activeSel.data;
        const dr = deadReckon(
          a.lat,
          a.lon,
          a.track_deg,
          a.gs_kn !== null ? a.gs_kn * KTS_TO_MS : 0,
          a.event_time,
          motionRefMs,
          MAX_AIR_EXTRAP_SEC
        );
        tone = a.is_military ? "watch" : "neutral";
        statusTag = a.is_military ? "MIL ADS-B" : "CIVIL ADS-B";
        title = `${a.callsign ?? a.icao24} (${a.aircraft_type ?? "?"})`;
        sourceLine = `${a.source_id.toUpperCase()} · NACp ${a.nac_p ?? "—"}`;
        lat = a.lat;
        lon = a.lon;
        rows = [
          { label: "EVENT", value: `Reg ${a.registration ?? "—"} · ${a.icao24.toUpperCase()}` },
          { label: "COORDS", value: `${a.lat.toFixed(4)}°, ${a.lon.toFixed(4)}°` },
          { label: "VESSEL", value: `${a.gs_kn?.toFixed(0) ?? "—"} kt · ${a.track_deg?.toFixed(0) ?? "—"}°` },
          { label: "AIRSPACE", value: `${a.alt_baro_ft ?? "—"} ft · sqk ${a.squawk ?? "—"}` },
          { label: "VERIFICATION", value: formatAgeLabel(dr) },
        ];
        break;
      }
      case "orbit": {
        const o = activeSel.data;
        tone = "neutral";
        statusTag = o.tle_line1 && o.tle_line2 ? "SGP4 LIVE" : "ORBIT";
        title = `${o.name}`;
        sourceLine = `NORAD ${o.norad_id} · ${o.constellation.toUpperCase()}`;
        lat = o.lat;
        lon = o.lon;
        rows = [
          { label: "EVENT", value: `alt ${o.alt_km} km · v ${o.vel_kms} km/s` },
          { label: "COORDS", value: `${o.lat.toFixed(4)}°, ${o.lon.toFixed(4)}°` },
          { label: "VESSEL", value: `Swath ${(o.footprint_radius_m / 1000).toFixed(0)} km` },
          { label: "AIRSPACE", value: `LEO · ${o.constellation.toUpperCase()}` },
          { label: "VERIFICATION", value: `Epoch ${formatUtcShort(o.epoch)}` },
        ];
        break;
      }
      case "entity": {
        const e = activeSel.data;
        tone = "neutral";
        statusTag = e.entity_type.replaceAll("_", " ").toUpperCase();
        title = e.name;
        sourceLine = e.aoi_id ? e.aoi_id.replaceAll("_", " ").toUpperCase() : "INFRASTRUCTURE";
        lat = e.lat;
        lon = e.lon;
        const linkCount = graphData
          ? graphData.edges.filter(
              (ge) =>
                ge.source === `entity:${e.entity_id}` || ge.target === `entity:${e.entity_id}`
            ).length
          : 0;
        rows = [
          { label: "EVENT", value: `${linkCount} linked graph edges` },
          { label: "COORDS", value: `${e.lat.toFixed(4)}°, ${e.lon.toFixed(4)}°` },
          { label: "VESSEL", value: e.identifiers[0] ? `${e.identifiers[0].scheme}: ${e.identifiers[0].value}` : "—" },
          { label: "AIRSPACE", value: e.geo_precision.toUpperCase() },
          { label: "VERIFICATION", value: e.artifact_id ? "SHA-256 Verified" : "OSM Static" },
        ];
        matchNodeIds = [`entity:${e.entity_id}`];
        break;
      }
      case "event": {
        const e = activeSel.data;
        tone = e.severity && e.severity >= 75 ? "watch" : "neutral";
        statusTag = e.source_id.toUpperCase();
        title = e.summary ?? e.logical_key;
        confidencePct = e.confidence !== null ? Math.round(e.confidence * 100) : null;
        sourceLine = `${e.event_type.replaceAll("_", " ").toUpperCase()}`;
        lat = e.lat;
        lon = e.lon;
        rows = [
          { label: "EVENT", value: e.event_type.replaceAll("_", " ") },
          {
            label: "COORDS",
            value:
              e.lat !== null && e.lon !== null
                ? `${e.lat.toFixed(4)}°, ${e.lon.toFixed(4)}°`
                : "Coarse / Global",
          },
          { label: "VESSEL", value: `r${e.revision_no} · ${e.knowledge_mode}` },
          { label: "AIRSPACE", value: e.geo_precision.toUpperCase() },
          { label: "VERIFICATION", value: `SHA-256 · ${formatUtcShort(e.event_time)}` },
        ];
        matchNodeIds = [`event:${e.id}`];
        break;
      }
      default:
        return null;
    }

    if (matchNodeIds.length > 0 && graphData && !rows[2].value.includes("MMSI")) {
      const idSet = new Set(matchNodeIds);
      const nodeMap = new Map(graphData.nodes.map((n) => [n.id, n]));
      for (const ge of graphData.edges) {
        const otherId = idSet.has(ge.source) ? ge.target : idSet.has(ge.target) ? ge.source : null;
        if (otherId && nodeMap.has(otherId)) {
          sourceLine = `${sourceLine} · ${ge.relation}`;
          break;
        }
      }
    }

    return {
      statusTag,
      title,
      tone,
      confidencePct,
      sourceLine,
      rows,
      lat,
      lon,
      sha256: extractSha(activeSel),
    };
  }, [activeSel, graphData, conclusions, motionRefMs]);

  const matchedVerdict = useMemo<VerdictItem | null>(() => {
    if (!activeSel || verdicts.length === 0) return null;
    if (activeSel.kind === "hotspot") {
      const exact = verdicts.find(
        (v) =>
          v.hotspot_id === activeSel.data.hotspot_id ||
          v.verdict_id === activeSel.data.hotspot_id
      );
      if (exact) return exact;
    }
    if (activeSel.kind === "alert") {
      const exact = verdicts.find((v) => v.verdict_id === `alert:${activeSel.data.alert_key}`);
      if (exact) return exact;
    }
    const lat = model?.lat ?? null;
    const lon = model?.lon ?? null;
    if (lat === null || lon === null) return null;
    let best: VerdictItem | null = null;
    let bestDist = 3.8; // ~400 km max proximity match
    for (const v of verdicts) {
      if (v.lat === null || v.lon === null) continue;
      const d = Math.hypot(v.lat - lat, v.lon - lon);
      if (d < bestDist) {
        bestDist = d;
        best = v;
      }
    }
    return best;
  }, [activeSel, verdicts, model]);

  if (inspectorOpen || watchlistOpen || layerDockOpen || !activeSel || !model) return null;

  const accent = toneColor(model.tone);
  const verdictTagColor = matchedVerdict
    ? matchedVerdict.signal_vs_noise === "CONFIRMED_PHYSICAL"
      ? "#D13D45"
      : matchedVerdict.signal_vs_noise === "MIXED"
        ? "#C78A2E"
        : "#7A8494"
    : accent;

  return (
    <aside className="dossier-card" aria-label="Target dossier">
      <div className="dossier-head">
        <div className="dossier-head-text">
          <div className="dossier-title">{model.title}</div>
          <div className="dossier-status" style={{ color: accent }}>
            <span className="dossier-status-dot" style={{ background: accent }} />
            <span>{model.statusTag}</span>
          </div>
        </div>
        <button
          type="button"
          className="dossier-close"
          aria-label="Dismiss target dossier"
          onClick={() => {
            if (isAutoMode) {
              setDossierDismissed(true);
            } else {
              setFocusedAlert(null);
              setSelection(null, false);
              setDossierDismissed(true);
            }
          }}
        >
          <X size={13} strokeWidth={1.25} />
        </button>
      </div>

      {matchedVerdict && (
        <div className="dossier-verdict-block">
          <div className="dossier-verdict-head">
            <span className="dossier-verdict-line">{matchedVerdict.verdict}</span>
            <div className="dossier-verdict-tags">
              <span
                className="dossier-verdict-tag mono"
                style={{ color: verdictTagColor, borderColor: verdictTagColor }}
              >
                {matchedVerdict.signal_vs_noise}
              </span>
              {typeof matchedVerdict.rhetoric_score === "number" && (
                <span className="dossier-axis-pill mono">
                  RHET {matchedVerdict.rhetoric_score.toFixed(2)}
                </span>
              )}
              {typeof matchedVerdict.physical_commitment_score === "number" && (
                <span className="dossier-axis-pill mono">
                  PHYS {matchedVerdict.physical_commitment_score.toFixed(2)}
                </span>
              )}
              {(matchedVerdict.domain_assessments ?? []).length > 0
                ? (matchedVerdict.domain_assessments ?? [])
                    .filter((da) => da.active_vote || da.direction === "STAND_DOWN")
                    .map((da) => (
                      <span
                        key={da.domain}
                        className={
                          da.direction === "STAND_DOWN"
                            ? "dossier-ctr-badge mono"
                            : "dossier-fam-badge mono"
                        }
                        title={`${da.domain} · ${da.status} · score ${da.domain_score.toFixed(2)} (${da.contributing_connectors.join(", ")})`}
                      >
                        {da.domain}
                        {da.corroboration_count > 1 ? ` ×${da.corroboration_count}` : ""}
                      </span>
                    ))
                : (matchedVerdict.active_physical_families ?? []).map((fam) => (
                    <span key={fam} className="dossier-fam-badge mono">
                      {fam.replace(/_/g, " ").slice(0, 8)}
                    </span>
                  ))}
              {(matchedVerdict.counter_indicators ?? []).length > 0 && (
                <span className="dossier-ctr-badge mono">
                  CTR {(matchedVerdict.counter_indicators ?? []).length}
                </span>
              )}
              {(matchedVerdict.sequence_motifs ?? []).length > 0 && (
                <span
                  className="dossier-fam-badge mono"
                  title={(matchedVerdict.sequence_motifs ?? [])
                    .map((m) => `${m.motif}: ${m.steps.join(" → ")}`)
                    .join(" | ")}
                >
                  MOTIF {(matchedVerdict.sequence_motifs ?? []).length}
                </span>
              )}
              {matchedVerdict.anti_echo_metrics?.echo_flag && (
                <span
                  className="dossier-ctr-badge mono"
                  title={`Low-entropy echo (H=${matchedVerdict.anti_echo_metrics.domain_entropy_norm ?? 0})`}
                >
                  ECHO
                </span>
              )}
              {matchedVerdict.data_coverage_tag === "INSUFFICIENT_PHYSICAL_DATA" && (
                <span
                  className="dossier-axis-pill mono"
                  title="Core physical feeds missing/unmatured — cannot declare DEADLINE_NO_EXECUTION"
                >
                  BLIND DATA
                </span>
              )}
              {matchedVerdict.go_nogo_env?.go_nogo && (
                <span
                  className="dossier-axis-pill mono"
                  title={`WX ${matchedVerdict.go_nogo_env.go_nogo} · Lunar ${Math.round((matchedVerdict.go_nogo_env.lunar?.illumination ?? 0) * 100)}% (${matchedVerdict.go_nogo_env.lunar?.visibility_class ?? ""})`}
                >
                  {matchedVerdict.go_nogo_env.go_nogo === "NO_GO" ? "WX NO-GO" : "WX"}
                </span>
              )}
            </div>
          </div>
          <div className="dossier-verdict-bars">
            <div className="dossier-verdict-bar-row mono">
              <span>MAT {Math.round(matchedVerdict.p_materialize * 100)}%</span>
              <span>NOISE {Math.round(matchedVerdict.p_noise_or_spin * 100)}%</span>
            </div>
            <div className="dossier-verdict-track">
              <div
                className="dossier-verdict-fill-mat"
                style={{ width: `${Math.round(matchedVerdict.p_materialize * 100)}%` }}
              />
              <div
                className="dossier-verdict-fill-noise"
                style={{ width: `${Math.round(matchedVerdict.p_noise_or_spin * 100)}%` }}
              />
            </div>
          </div>
          <div className="dossier-verdict-next mono">{matchedVerdict.predicted_next}</div>
        </div>
      )}

      {model.confidencePct !== null && (
        <div className="dossier-conf-block">
          <div className="dossier-conf-top">
            <div>
              <span className="dossier-conf-lbl">CONFIDENCE</span>
              <span className="dossier-conf-num mono">{model.confidencePct}%</span>
            </div>
            <MiniSparkline values={alertSparkValues} color={accent} />
          </div>
          <div className="dossier-conf-track">
            <div
              className="dossier-conf-fill"
              style={{ width: `${model.confidencePct}%`, background: accent }}
            />
          </div>
          {model.sourceLine && <div className="dossier-source-line mono">{model.sourceLine}</div>}
        </div>
      )}

      <div className="dossier-rows">
        {model.rows.map((r) => (
          <div key={r.label} className="dossier-row">
            <span className="dossier-row-lbl">{r.label}</span>
            <span className="dossier-row-val mono">{r.value}</span>
          </div>
        ))}
      </div>

      <div className="dossier-footer">
        <button
          type="button"
          className="dossier-sha-link mono"
          onClick={() => {
            if (model.sha256) {
              setSelection(activeSel, true);
              setInspectorTab("detail");
              setInspectorOpen(true);
              onInspectArtifact(model.sha256);
            } else if (autoAlert && isAutoMode) {
              onFocusAlert(autoAlert);
            } else {
              setSelection(activeSel, true);
              setInspectorTab("detail");
              setInspectorOpen(true);
            }
          }}
        >
          <span>
            {model.sha256
              ? `Inspect SHA-256 · ${model.sha256.slice(0, 8)}…`
              : "Inspect Details"}
          </span>
          <ArrowUpRight size={11} strokeWidth={1.25} />
        </button>

        <button
          type="button"
          className="dossier-pulse-link"
          onClick={() => {
            if (model.lat !== null && model.lon !== null) {
              flyTo(model.lat, model.lon, 6.2, undefined, true);
            } else {
              onOpenWatchlist();
            }
          }}
        >
          {model.lat !== null && model.lon !== null ? "Focus" : "Pulse"}
        </button>
      </div>
    </aside>
  );
}
