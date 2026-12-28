import { useEffect, useMemo, useRef } from "react";
import {
  Compass,
  Link2,
  Loader2,
  MapPin,
  Network,
  ShieldAlert,
  Wind,
  X,
} from "lucide-react";
import {
  deadReckon,
  formatAgeLabel,
  KTS_TO_MS,
  MAX_AIR_EXTRAP_SEC,
  MAX_SEA_EXTRAP_SEC,
} from "../../lib/motion";
import {
  formatFlightLevel,
  formatUtcShort,
  severityColor,
} from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { Selection } from "../../types/api";
import { ProvenanceCard, type ArtifactRef } from "./ProvenanceCard";

interface InspectorPanelProps {
  onInspectArtifact: (
    sha256: string,
    opts?: { csvRow?: number; featureIndex?: number }
  ) => void;
  onLoadEntityDetail: (entityId: string) => void;
}

function getHeaderInfo(sel: Selection): {
  kindLabel: string;
  title: string;
  severity?: string;
  lat?: number | null;
  lon?: number | null;
} {
  switch (sel.kind) {
    case "alert":
      return {
        kindLabel: "FUSION ALERT",
        title: sel.data.title,
        severity: sel.data.severity,
        lat: sel.data.lat,
        lon: sel.data.lon,
      };
    case "hotspot":
      return {
        kindLabel: `HOTSPOT · ${sel.data.kind.toUpperCase()}`,
        title: sel.data.name,
        severity: sel.data.level.startsWith("L3") || sel.data.level.startsWith("L4")
          ? "critical"
          : sel.data.level.startsWith("L2")
            ? "high"
            : "low",
        lat: sel.data.lat,
        lon: sel.data.lon,
      };
    case "entity":
      return {
        kindLabel: sel.data.entity_type.replaceAll("_", " ").toUpperCase(),
        title: sel.data.name,
        lat: sel.data.lat,
        lon: sel.data.lon,
      };
    case "event":
      return {
        kindLabel: `${sel.data.source_id.toUpperCase()} · ${sel.data.event_type}`,
        title: sel.data.summary ?? sel.data.logical_key,
        severity: sel.data.severity && sel.data.severity >= 70 ? "high" : "medium",
        lat: sel.data.lat,
        lon: sel.data.lon,
      };
    case "track":
      return {
        kindLabel: `${sel.data.kind.toUpperCase()} · ${sel.data.dataset}`,
        title: `${sel.data.label} (${sel.data.track_id})`,
        lat: sel.data.lat,
        lon: sel.data.lon,
      };
    case "adsb":
      return {
        kindLabel: sel.data.is_military ? "MILITARY ADS-B" : "CIVIL ADS-B",
        title: `${sel.data.callsign ?? sel.data.icao24} (${sel.data.aircraft_type ?? "?"})`,
        severity: sel.data.is_military ? "high" : undefined,
        lat: sel.data.lat,
        lon: sel.data.lon,
      };
    case "sar":
      return {
        kindLabel: "S-1 CFAR (PREVIEW)",
        title: sel.data.detection_kind.replaceAll("_", " "),
        severity: "medium",
        lat: sel.data.lat,
        lon: sel.data.lon,
      };
    case "orbit":
      return {
        kindLabel: `ORBIT · ${sel.data.constellation.toUpperCase()}`,
        title: `${sel.data.name} (NORAD ${sel.data.norad_id})`,
        lat: sel.data.lat,
        lon: sel.data.lon,
      };
    case "event_link":
      return {
        kindLabel: `EVENT LINK · ${sel.data.relation_type}`,
        title: sel.data.logical_key,
        lat: sel.data.src_pos[1],
        lon: sel.data.src_pos[0],
      };
    case "entity_link":
      return {
        kindLabel: `INFRA EXPOSURE · ${Math.round(sel.data.score * 100)}%`,
        title: sel.data.entity_name,
        severity: "high",
        lat: sel.data.dst_pos[1],
        lon: sel.data.dst_pos[0],
      };
    case "graph_node":
      return {
        kindLabel: `GRAPH · ${sel.data.kind.toUpperCase()}`,
        title: sel.data.label,
        severity: sel.data.severity,
        lat: sel.data.lat,
        lon: sel.data.lon,
      };
    case "sanction":
      return {
        kindLabel: `OFAC SDN · ${sel.data.schema_type}`,
        title: sel.data.caption,
        severity: "critical",
      };
    case "feed_item":
      return {
        kindLabel: `${sel.data.source_id.toUpperCase()} · ${sel.data.domain}`,
        title: sel.data.title,
        severity: sel.data.severity,
      };
  }
}

export function InspectorPanel({
  onInspectArtifact,
  onLoadEntityDetail,
}: InspectorPanelProps) {
  const open = useTerminalStore((s) => s.inspectorOpen);
  const tab = useTerminalStore((s) => s.inspectorTab);
  const selection = useTerminalStore((s) => s.selection);
  const dossier = useTerminalStore((s) => s.dossier);
  const dossierLoading = useTerminalStore((s) => s.dossierLoading);
  const entityDetail = useTerminalStore((s) => s.entityDetail);
  const entityDetailLoading = useTerminalStore((s) => s.entityDetailLoading);
  const graphData = useTerminalStore((s) => s.graphData);
  const snapshot = useTerminalStore((s) => s.snapshot);
  const liveClockMs = useTerminalStore((s) => s.liveClockMs);
  const tV = useTerminalStore((s) => s.tV);
  const lockTk = useTerminalStore((s) => s.lockTk);
  const playing = useTerminalStore((s) => s.playing);
  const livePush = useTerminalStore((s) => s.livePush);
  const setOpen = useTerminalStore((s) => s.setInspectorOpen);
  const setTab = useTerminalStore((s) => s.setInspectorTab);
  const setSelection = useTerminalStore((s) => s.setSelection);
  const setWorkspace = useTerminalStore((s) => s.setWorkspace);
  const flyTo = useTerminalStore((s) => s.flyTo);

  const motionRefMs = useMemo(() => {
    if (!lockTk && !playing && livePush) return liveClockMs;
    const ms = new Date(tV).getTime();
    return Number.isNaN(ms) ? liveClockMs : ms;
  }, [lockTk, playing, livePush, liveClockMs, tV]);

  const activeTrackDr = useMemo(() => {
    if (!selection) return undefined;
    if (selection.kind === "track") {
      const tr = selection.data;
      const spdMs = tr.kind === "aircraft" ? tr.velocity : tr.velocity * KTS_TO_MS;
      const maxSec = tr.kind === "aircraft" ? MAX_AIR_EXTRAP_SEC : MAX_SEA_EXTRAP_SEC;
      return deadReckon(tr.lat, tr.lon, tr.heading_deg, spdMs, tr.event_time, motionRefMs, maxSec);
    }
    if (selection.kind === "adsb") {
      const a = selection.data;
      const spdMs = a.gs_kn !== null ? a.gs_kn * KTS_TO_MS : 0;
      return deadReckon(a.lat, a.lon, a.track_deg, spdMs, a.event_time, motionRefMs, MAX_AIR_EXTRAP_SEC);
    }
    return undefined;
  }, [selection, motionRefMs]);

  // Auto-load enriched /api/entities/{id} ONCE per selected entity id (prevents infinite fetch loops on parent re-renders)
  const lastLoadedEntityIdRef = useRef<string | null>(null);
  useEffect(() => {
    let targetId: string | null = null;
    if (selection?.kind === "entity") {
      targetId = selection.data.entity_id;
    } else if (
      selection?.kind === "graph_node" &&
      typeof selection.data.meta.entity_id === "string"
    ) {
      targetId = selection.data.meta.entity_id;
    }
    if (!targetId) {
      lastLoadedEntityIdRef.current = null;
      return;
    }
    if (lastLoadedEntityIdRef.current === targetId) return;
    lastLoadedEntityIdRef.current = targetId;
    onLoadEntityDetail(targetId);
  }, [selection, onLoadEntityDetail]);

  const artifactRefs = useMemo<ArtifactRef[]>(() => {
    if (!selection) return [];
    const out: ArtifactRef[] = [];
    const d = selection.data as unknown as Record<string, unknown>;
    if (typeof d.artifact_id === "string") {
      let csvRow: number | undefined;
      let featureIndex: number | undefined;
      if (selection.kind === "event" && selection.data.provenance_locator) {
        const loc = selection.data.provenance_locator;
        if (typeof loc.csv_row === "number") csvRow = loc.csv_row;
        if (typeof loc.json_path === "string") {
          const m = /\[(\d+)\]/.exec(loc.json_path);
          if (m) featureIndex = Number(m[1]);
        }
      }
      out.push({ label: "Primary Bronze Record", sha256: d.artifact_id, csvRow, featureIndex });
    }
    if (selection.kind === "alert") {
      const ev = selection.data.evidence;
      if (typeof ev.ais_artifact === "string")
        out.push({ label: "AIS Track Artifact", sha256: ev.ais_artifact });
      if (typeof ev.sanction_artifact === "string")
        out.push({ label: "OFAC SDN List Artifact", sha256: ev.sanction_artifact });
      if (typeof ev.artifact_id === "string")
        out.push({ label: "EW / Sensor Artifact", sha256: ev.artifact_id });
    }
    if (selection.kind === "graph_node") {
      const ev = selection.data.meta.evidence as Record<string, unknown> | undefined;
      if (ev && typeof ev.ais_artifact === "string")
        out.push({ label: "AIS Track Artifact", sha256: ev.ais_artifact });
      if (ev && typeof ev.sanction_artifact === "string")
        out.push({ label: "OFAC SDN Artifact", sha256: ev.sanction_artifact });
    }
    if (entityDetail?.corporate_edges) {
      for (const ce of entityDetail.corporate_edges.slice(0, 2)) {
        out.push({ label: `SEC Edge (${ce.label_value ?? ce.relation_type})`, sha256: ce.artifact_id });
      }
    }
    return out;
  }, [selection, entityDetail]);

  // Connected neighbors from live graph + snapshot
  const neighbors = useMemo(() => {
    if (!selection || !graphData) return [];
    let matchIds: string[] = [];
    if (selection.kind === "graph_node") matchIds = [selection.data.id];
    else if (selection.kind === "alert") matchIds = [`alert:${selection.data.id}`];
    else if (selection.kind === "entity") matchIds = [`entity:${selection.data.entity_id}`];
    else if (selection.kind === "event") matchIds = [`event:${selection.data.id}`];
    else if (selection.kind === "track") matchIds = [`vessel:${selection.data.track_id}`];
    else if (selection.kind === "sanction") matchIds = [`sanction:${selection.data.entry_key}`];

    const idSet = new Set(matchIds);
    const nodeMap = new Map(graphData.nodes.map((n) => [n.id, n]));
    const items: { relation: string; node: (typeof graphData.nodes)[number] }[] = [];
    for (const e of graphData.edges) {
      if (idSet.has(e.source) && nodeMap.has(e.target)) {
        items.push({ relation: e.relation, node: nodeMap.get(e.target)! });
      } else if (idSet.has(e.target) && nodeMap.has(e.source)) {
        items.push({ relation: e.relation, node: nodeMap.get(e.source)! });
      }
    }
    return items.slice(0, 12);
  }, [selection, graphData]);

  // Snapshot event-entity links for event/entity selections
  const snapLinks = useMemo(() => {
    if (!selection || !snapshot) return [];
    if (selection.kind === "event") {
      return snapshot.event_entity_links.filter((l) => l.event_id === selection.data.id);
    }
    if (selection.kind === "entity") {
      return snapshot.event_entity_links.filter((l) => l.entity_id === selection.data.entity_id);
    }
    return [];
  }, [selection, snapshot]);

  if (open) {
    // keep rendering
  } else return null;

  const header = selection ? getHeaderInfo(selection) : null;

  return (
    <aside className="inspector-panel glass" aria-label="Context and provenance inspector">
      <div className="inspector-header">
        <div className="segmented" style={{ flex: 1 }}>
          <button
            type="button"
            className={`seg-btn ${tab === "detail" ? "active" : ""}`}
            onClick={() => setTab("detail")}
          >
            Context
          </button>
          <button
            type="button"
            className={`seg-btn ${tab === "dossier" ? "active" : ""}`}
            onClick={() => setTab("dossier")}
          >
            Area Dossier
          </button>
        </div>
        <button
          type="button"
          className="btn btn-xs btn-icon"
          aria-label="Close inspector"
          onClick={() => setOpen(false)}
        >
          <X size={13} />
        </button>
      </div>

      <div className="inspector-body">
        {tab === "detail" && !selection && (
          <div className="empty-state">
            Select any vessel, aircraft, event, alert, corporate node, or link to inspect connections and Bronze SHA-256 provenance.
          </div>
        )}

        {tab === "detail" && selection && header && (
          <>
            {/* Header Summary */}
            <div className="insp-card">
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6, flexWrap: "wrap" }}>
                <span className="eyebrow" style={{ color: header.severity ? severityColor(header.severity) : "var(--text-secondary)" }}>
                  {header.kindLabel}
                </span>
                {header.severity && (
                  <span className={`badge badge-${header.severity.toLowerCase()}`}>
                    {header.severity}
                  </span>
                )}
              </div>

              <div style={{ fontSize: 14, fontWeight: 600, color: "var(--text-primary)", lineHeight: 1.3 }}>
                {header.title}
              </div>

              {/* Honest Caveat Badges */}
              <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                {selection.kind === "sar" && (
                  <span className="badge badge-preview">S-1 CFAR (Preview)</span>
                )}
                {selection.kind === "event" &&
                  (selection.data.geo_precision === "country" ||
                    selection.data.geo_precision === "admin1") && (
                    <span className="badge badge-warn">
                      Coarse Geo ({selection.data.geo_precision})
                    </span>
                  )}
                {selection.kind === "alert" && selection.data.suppressed_reason && (
                  <span className="badge badge-suppressed">
                    SUPPRESSED: {selection.data.suppressed_reason}
                  </span>
                )}
                {selection.kind === "alert" &&
                  selection.data.alert_type === "ew_jamming_candidate" &&
                  selection.data.title.toLowerCase().includes("single-source") && (
                    <span className="badge badge-warn">Single-Source</span>
                  )}
                {selection.kind === "graph_node" &&
                  selection.data.meta.data_tier === "EOD_DELAYED" && (
                    <span className="badge badge-eod">EOD_DELAYED · READ-ONLY</span>
                  )}
                {selection.kind === "sanction" && (
                  <span className="badge badge-critical">
                    <ShieldAlert size={10} />
                    {selection.data.authority ?? "OFAC"} SDN
                  </span>
                )}
              </div>

              {/* Action buttons */}
              <div style={{ display: "flex", gap: 6, marginTop: 2 }}>
                {header.lat !== null &&
                  header.lat !== undefined &&
                  header.lon !== null &&
                  header.lon !== undefined && (
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      style={{ flex: 1 }}
                      onClick={() => {
                        const isBaltic = (header.lat as number) > 56 && (header.lon as number) > 18 && (header.lon as number) < 32;
                        flyTo(
                          header.lat as number,
                          header.lon as number,
                          isBaltic ? 8.2 : 8.5,
                          isBaltic ? "baltic_ais" : undefined,
                          !isBaltic
                        );
                      }}
                    >
                      <Compass size={12} />
                      Fly to Globe
                    </button>
                  )}
                <button
                  type="button"
                  className="btn btn-xs"
                  style={{ flex: 1 }}
                  onClick={() => setWorkspace("graph")}
                >
                  <Network size={12} />
                  Link Graph
                </button>
              </div>
            </div>

            {/* Structured Telemetry Grid */}
            <div className="insp-card">
              <span className="eyebrow">Telemetry &amp; Attributes</span>
              <div className="kv-grid">
                {header.lat !== null &&
                  header.lat !== undefined &&
                  header.lon !== null &&
                  header.lon !== undefined && (
                    <div className="kv-item">
                      <span className="kv-label">Coordinates</span>
                      <span className="kv-val">
                        {header.lat.toFixed(4)}, {header.lon.toFixed(4)}
                      </span>
                    </div>
                  )}

                {selection.kind === "alert" && (
                  <>
                    <div className="kv-item">
                      <span className="kv-label">Score</span>
                      <span className="kv-val">{selection.data.score.toFixed(1)} / 100</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Alert Type</span>
                      <span className="kv-val">{selection.data.alert_type}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">H3 r5</span>
                      <span className="kv-val">{selection.data.h3_r5 ?? "—"}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Ingested (T_k)</span>
                      <span className="kv-val">{formatUtcShort(selection.data.ingested_at)}</span>
                    </div>
                  </>
                )}

                {selection.kind === "track" && (
                  <>
                    <div className="kv-item">
                      <span className="kv-label">Speed</span>
                      <span className="kv-val">
                        {selection.data.kind === "aircraft"
                          ? `${Math.round(selection.data.velocity * 1.94384)} kt`
                          : `${selection.data.velocity.toFixed(1)} kn`}
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Heading</span>
                      <span className="kv-val">{Math.round(selection.data.heading_deg)}°</span>
                    </div>
                    {selection.data.kind === "aircraft" && (
                      <div className="kv-item">
                        <span className="kv-label">Altitude</span>
                        <span className="kv-val">{formatFlightLevel(selection.data.altitude_m)}</span>
                      </div>
                    )}
                    <div className="kv-item">
                      <span className="kv-label">Valid (T_v)</span>
                      <span className="kv-val">{formatUtcShort(selection.data.event_time)}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Track Points</span>
                      <span className="kv-val">{selection.data.trail.length}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Ping Age / DR</span>
                      <span
                        className="kv-val"
                        style={{
                          color: activeTrackDr?.isStale
                            ? "var(--sig-amber-soft)"
                            : "var(--text-primary)",
                        }}
                      >
                        {formatAgeLabel(activeTrackDr)}
                      </span>
                    </div>
                  </>
                )}

                {selection.kind === "adsb" && (
                  <>
                    <div className="kv-item">
                      <span className="kv-label">ICAO24</span>
                      <span className="kv-val">{selection.data.icao24.toUpperCase()}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Registration</span>
                      <span className="kv-val">{selection.data.registration ?? "—"}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Baro Alt</span>
                      <span className="kv-val">{selection.data.alt_baro_ft ?? "—"} ft</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">NACp</span>
                      <span className="kv-val">{selection.data.nac_p ?? "—"}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Squawk</span>
                      <span className="kv-val">{selection.data.squawk ?? "—"}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">GS / Track</span>
                      <span className="kv-val">
                        {selection.data.gs_kn?.toFixed(0) ?? "?"} kt / {selection.data.track_deg?.toFixed(0) ?? "?"}°
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Ping Age / DR</span>
                      <span
                        className="kv-val"
                        style={{
                          color: activeTrackDr?.isStale
                            ? "var(--sig-amber-soft)"
                            : "var(--text-primary)",
                        }}
                      >
                        {formatAgeLabel(activeTrackDr)}
                      </span>
                    </div>
                  </>
                )}

                {selection.kind === "event" && (
                  <>
                    <div className="kv-item">
                      <span className="kv-label">Valid (T_v)</span>
                      <span className="kv-val">{formatUtcShort(selection.data.event_time)}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Ingested (T_k)</span>
                      <span className="kv-val">{formatUtcShort(selection.data.ingested_at)}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Geo Precision</span>
                      <span className="kv-val">{selection.data.geo_precision}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Revision</span>
                      <span className="kv-val">r{selection.data.revision_no}</span>
                    </div>
                  </>
                )}

                {selection.kind === "orbit" && (
                  <>
                    <div className="kv-item">
                      <span className="kv-label">Altitude</span>
                      <span className="kv-val">{selection.data.alt_km} km</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Velocity</span>
                      <span className="kv-val">{selection.data.vel_kms} km/s</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Propagator</span>
                      <span className="kv-val">
                        {selection.data.tle_line1 && selection.data.tle_line2
                          ? "SGP4 live (1s)"
                          : "Server snapshot"}
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">TLE Epoch</span>
                      <span className="kv-val">{formatUtcShort(selection.data.epoch)}</span>
                    </div>
                  </>
                )}

                {selection.kind === "hotspot" && (
                  <>
                    <div className="kv-item">
                      <span className="kv-label">Level</span>
                      <span className="kv-val">{selection.data.level}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Score</span>
                      <span className="kv-val">{Math.round(selection.data.score)}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Domains</span>
                      <span className="kv-val">
                        {selection.data.signal_domains.join(", ") || "—"}
                      </span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Signals</span>
                      <span className="kv-val">
                        {selection.data.event_count} ev · {selection.data.gpsjam_cells} ew · {selection.data.alert_count} al
                      </span>
                    </div>
                  </>
                )}

                {selection.kind === "sar" && (
                  <>
                    <div className="kv-item">
                      <span className="kv-label">SNR</span>
                      <span className="kv-val">{selection.data.snr_db?.toFixed(1) ?? "—"} dB</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Score</span>
                      <span className="kv-val">{selection.data.score.toFixed(2)}</span>
                    </div>
                    <div className="kv-item">
                      <span className="kv-label">Detector</span>
                      <span className="kv-val">{selection.data.detector_version}</span>
                    </div>
                  </>
                )}
              </div>

              {selection.kind === "alert" && selection.data.summary && (
                <div style={{ fontSize: 11.5, color: "var(--text-secondary)", lineHeight: 1.45 }}>
                  {selection.data.summary}
                </div>
              )}

              {selection.kind === "sanction" && selection.data.programs.length > 0 && (
                <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                  <span className="kv-label">Programs</span>
                  {selection.data.programs.map((p, i) => (
                    <div key={i} className="mono" style={{ fontSize: 10, color: "#fda4af" }}>
                      {p}
                    </div>
                  ))}
                </div>
              )}

              {selection.kind === "entity" && selection.data.identifiers.length > 0 && (
                <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                  {selection.data.identifiers.map((id, i) => (
                    <span key={i} className="badge badge-cyan">
                      {id.scheme}: {id.value}
                    </span>
                  ))}
                </div>
              )}

              {selection.kind === "graph_node" && (
                <div style={{ fontSize: 11, color: "var(--text-secondary)" }}>
                  {selection.data.sublabel}
                </div>
              )}
            </div>

            {/* Enriched Entity Detail (Corporate Edges / Sanctions) */}
            {entityDetailLoading && (
              <div className="insp-card" style={{ flexDirection: "row", alignItems: "center", gap: 7, fontSize: 11, color: "var(--text-muted)" }}>
                <Loader2 size={12} className="spin" color="#9aa3ae" />
                Loading corporate edges &amp; sanctions…
              </div>
            )}

            {entityDetail &&
              (entityDetail.corporate_edges.length > 0 ||
                entityDetail.sanctions.length > 0 ||
                entityDetail.linked_events.length > 0) && (
                <div className="insp-card">
                  <span className="eyebrow" style={{ display: "flex", alignItems: "center", gap: 5 }}>
                    <Link2 size={11} color="#6f9e7e" />
                    Entity Relationships
                  </span>
                  {entityDetail.corporate_edges.map((ce) => (
                    <div key={ce.id} className="link-item" style={{ cursor: "default" }}>
                      <div style={{ display: "flex", flexDirection: "column" }}>
                        <span style={{ fontSize: 11, color: "var(--text-primary)" }}>
                          {ce.relation_type} → {ce.label_value ?? ce.dst_name ?? "?"}
                        </span>
                        <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                          {String(ce.properties.exchange ?? "")} {String(ce.properties.cik ?? "")}
                        </span>
                      </div>
                      <span className="badge badge-eod">CORP</span>
                    </div>
                  ))}
                  {entityDetail.sanctions.map((sc) => (
                    <button
                      key={sc.entry_key}
                      type="button"
                      className="link-item"
                      onClick={() => setSelection({ kind: "sanction", data: sc }, true)}
                    >
                      <span style={{ fontSize: 11, color: "#fda4af" }}>{sc.caption}</span>
                      <span className="badge badge-critical">{sc.authority ?? "OFAC"}</span>
                    </button>
                  ))}
                  {entityDetail.linked_events.map((ev) => (
                    <div key={ev.event_id} className="link-item" style={{ cursor: "default" }}>
                      <div style={{ minWidth: 0 }}>
                        <div style={{ fontSize: 11, color: "var(--text-primary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {ev.summary ?? ev.logical_key}
                        </div>
                        <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                          {ev.relation_type} · {Math.round(ev.score * 100)}%
                        </span>
                      </div>
                    </div>
                  ))}
                </div>
              )}

            {/* Graph Neighbors */}
            {(neighbors.length > 0 || snapLinks.length > 0) && (
              <div className="insp-card">
                <span className="eyebrow" style={{ display: "flex", alignItems: "center", gap: 5 }}>
                  <Network size={11} color="#9aa3ae" />
                  Connected Network ({neighbors.length + snapLinks.length})
                </span>
                <div style={{ display: "flex", flexDirection: "column", gap: 5 }}>
                  {neighbors.map(({ relation, node }) => (
                    <button
                      key={`${relation}-${node.id}`}
                      type="button"
                      className="link-item"
                      onClick={() => setSelection({ kind: "graph_node", data: node }, true)}
                    >
                      <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
                        <span style={{ fontSize: 11, color: "var(--text-primary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {node.label}
                        </span>
                        <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                          {relation} · {node.kind}
                        </span>
                      </div>
                      <span className="badge">{node.group}</span>
                    </button>
                  ))}
                  {neighbors.length === 0 &&
                    snapLinks.map((lk) => (
                      <button
                        key={lk.id}
                        type="button"
                        className="link-item"
                        onClick={() => setSelection({ kind: "entity_link", data: lk }, true)}
                      >
                        <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
                          <span style={{ fontSize: 11, color: "var(--text-primary)" }}>
                            {lk.entity_name}
                          </span>
                          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                            {lk.relation_type} · {Math.round(lk.score * 100)}%
                          </span>
                        </div>
                        <span className="badge badge-high">{lk.entity_type}</span>
                      </button>
                    ))}
                </div>
              </div>
            )}

            {/* Bronze SHA-256 Provenance */}
            <ProvenanceCard refs={artifactRefs} onInspect={onInspectArtifact} />

            {/* Collapsible Raw JSON */}
            <details className="insp-card">
              <summary className="eyebrow" style={{ cursor: "pointer" }}>
                Raw JSON Record
              </summary>
              <pre className="raw-pre" style={{ marginTop: 8 }}>
                {JSON.stringify(selection.data, null, 2)}
              </pre>
            </details>
          </>
        )}

        {tab === "dossier" && (
          <>
            {dossierLoading && (
              <div className="empty-state">
                <Loader2 size={16} className="spin" color="#9aa3ae" />
                Scanning 25 km coordinate radius…
              </div>
            )}
            {!dossierLoading && !dossier && (
              <div className="empty-state">
                <MapPin size={20} color="#9aa3ae" />
                Click any empty coordinate on the 3D globe to generate a live 25 km bitemporal Area Dossier.
              </div>
            )}
            {!dossierLoading && dossier && (
              <>
                <div className="insp-card">
                  <span className="eyebrow">
                    Area Dossier · {dossier.query.radius_km} km
                  </span>
                  <div className="mono" style={{ fontSize: 13, fontWeight: 600 }}>
                    {dossier.query.lat.toFixed(4)}°, {dossier.query.lon.toFixed(4)}°
                  </div>
                  {dossier.weather && (
                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: 6,
                        fontSize: 10.5,
                        color: "#7ab0b9",
                      }}
                      className="mono"
                    >
                      <Wind size={13} />
                      Wind {dossier.weather.wind_speed_10m_ms?.toFixed(1) ?? "?"} m/s · Wave{" "}
                      {dossier.weather.wave_height_m?.toFixed(2) ?? "—"} m · SST{" "}
                      {dossier.weather.sea_surface_temp_c?.toFixed(1) ?? "—"}°C
                    </div>
                  )}
                </div>

                <div className="insp-card">
                  <span className="eyebrow">Infrastructure ({dossier.entities.length})</span>
                  {dossier.entities.length === 0 ? (
                    <span style={{ fontSize: 11, color: "var(--text-muted)" }}>None within 25 km.</span>
                  ) : (
                    dossier.entities.slice(0, 10).map((e) => (
                      <div key={e.entity_id} className="link-item" style={{ cursor: "default" }}>
                        <span style={{ fontSize: 11, color: "var(--text-primary)" }}>
                          {e.name} <span style={{ color: "var(--text-muted)" }}>({e.entity_type})</span>
                        </span>
                        <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>
                          {e.distance_km} km
                        </span>
                      </div>
                    ))
                  )}
                </div>

                <div className="insp-card">
                  <span className="eyebrow">Live Tracks ({dossier.tracks.length})</span>
                  {dossier.tracks.length === 0 ? (
                    <span style={{ fontSize: 11, color: "var(--text-muted)" }}>None within 25 km.</span>
                  ) : (
                    dossier.tracks.slice(0, 10).map((t, i) => (
                      <div key={`${t.dataset}-${t.track_id}-${i}`} className="link-item" style={{ cursor: "default" }}>
                        <span style={{ fontSize: 11, color: "var(--text-primary)" }}>{t.label}</span>
                        <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>
                          {t.distance_km} km
                        </span>
                      </div>
                    ))
                  )}
                </div>

                <div className="insp-card">
                  <span className="eyebrow">Events ({dossier.events.length})</span>
                  {dossier.events.length === 0 ? (
                    <span style={{ fontSize: 11, color: "var(--text-muted)" }}>None within 25 km.</span>
                  ) : (
                    dossier.events.slice(0, 8).map((ev) => (
                      <div key={ev.event_id} className="link-item" style={{ cursor: "default" }}>
                        <span style={{ fontSize: 11, color: "var(--text-primary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {ev.summary ?? ev.logical_key}
                        </span>
                        <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)", flexShrink: 0 }}>
                          {ev.distance_km} km
                        </span>
                      </div>
                    ))
                  )}
                </div>

                <div className="insp-card">
                  <span className="eyebrow">Overhead Satellites ({dossier.overhead_satellites.length})</span>
                  {dossier.overhead_satellites.map((s) => (
                    <div key={s.name} className="link-item" style={{ cursor: "default" }}>
                      <span style={{ fontSize: 11, color: "var(--text-primary)" }}>
                        {s.name} <span style={{ color: "var(--text-muted)" }}>({s.alt_km} km)</span>
                      </span>
                      <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>
                        {s.distance_km} km
                      </span>
                    </div>
                  ))}
                </div>
              </>
            )}
          </>
        )}
      </div>
    </aside>
  );
}
