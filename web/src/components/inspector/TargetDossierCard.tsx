import { useMemo } from "react";
import { Crosshair, FileCode2, ListFilter, X } from "lucide-react";
import {
  deadReckon,
  formatAgeLabel,
  KTS_TO_MS,
  MAX_AIR_EXTRAP_SEC,
  MAX_SEA_EXTRAP_SEC,
} from "../../lib/motion";
import { formatFlightLevel, formatUtcShort } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { FusionAlert, Selection } from "../../types/api";

interface TargetDossierCardProps {
  onFocusAlert: (al: FusionAlert) => void;
  onInspectArtifact: (sha256: string) => void;
  onOpenWatchlist: () => void;
}

type AccentTone = "critical" | "watch" | "neutral";

function toneColor(tone: AccentTone): string {
  if (tone === "critical") return "#C93B43";
  if (tone === "watch") return "#C78A2E";
  return "#7C8798";
}

function tierFromLevel(level: string | null | undefined): AccentTone {
  const up = (level ?? "").toUpperCase();
  if (up === "CRITICAL" || up === "L4_CONFIRMED" || up.includes("OFAC") || up.includes("SANCTION")) {
    return "critical";
  }
  if (up === "HIGH" || up === "L3_HIGH" || up === "L2_ELEVATED" || up === "L4_UNCORROBORATED" || up.includes("EW")) {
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
  const dossierDismissed = useTerminalStore((s) => s.dossierDismissed);
  const inspectorOpen = useTerminalStore((s) => s.inspectorOpen);
  const watchlistOpen = useTerminalStore((s) => s.watchlistOpen);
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

  // Smart progressive disclosure:
  // Surface automatically ONLY for an un-suppressed CRITICAL / L4 / OFAC alert if nothing else is selected.
  const autoAlert = useMemo<FusionAlert | null>(() => {
    if (selection || focusedAlert || dossierDismissed) return null;
    const critical = alerts.find(
      (a) =>
        !a.suppressed_reason &&
        (a.severity === "critical" ||
          a.alert_type === "sanctioned_or_dark_vessel" ||
          a.title.toUpperCase().includes("OFAC"))
    );
    return critical ?? null;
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

  const model = useMemo(() => {
    if (!activeSel) return null;

    let kicker = "";
    let title = "";
    let tone: AccentTone = "neutral";
    let confidencePct: number | null = null;
    let lat: number | null = null;
    let lon: number | null = null;
    let facts: { label: string; value: string }[] = [];
    let matchNodeIds: string[] = [];
    let linkedNames: { label: string; relation: string; lat: number | null; lon: number | null }[] = [];

    switch (activeSel.kind) {
      case "alert": {
        const a = activeSel.data;
        tone = a.alert_type === "sanctioned_or_dark_vessel" ? "critical" : tierFromLevel(a.severity);
        kicker = isAutoMode ? "ACTIVE CRITICAL" : a.alert_type.replaceAll("_", " ").toUpperCase();
        title = a.title;
        confidencePct = Math.max(0, Math.min(100, Math.round(a.score)));
        lat = a.lat;
        lon = a.lon;
        facts = [
          { label: "SEVERITY", value: a.severity.toUpperCase() },
          { label: "SCORE", value: `${Math.round(a.score)} / 100` },
          { label: "INGESTED", value: formatUtcShort(a.ingested_at) },
        ];
        if (a.region_label) facts.push({ label: "REGION", value: a.region_label });
        matchNodeIds = [`alert:${a.id}`];
        break;
      }
      case "hotspot": {
        const h = activeSel.data;
        tone = tierFromLevel(h.level);
        kicker = `HOTSPOT · ${h.kind.toUpperCase()}`;
        title = h.name;
        confidencePct = Math.max(0, Math.min(100, Math.round(h.score)));
        lat = h.lat;
        lon = h.lon;
        facts = [
          { label: "LEVEL", value: h.level },
          { label: "DOMAINS", value: h.signal_domains.slice(0, 3).join(", ") || "—" },
          { label: "SIGNALS", value: `${h.event_count} EV · ${h.gpsjam_cells} EW · ${h.alert_count} AL` },
        ];
        const conc = conclusions.find((c) => c.hotspot_id === h.hotspot_id);
        if (conc) {
          for (const ref of [...conc.linked_entities, ...conc.exposed_infrastructure].slice(0, 4)) {
            linkedNames.push({
              label: ref.name,
              relation: ref.type ?? "linked",
              lat: null,
              lon: null,
            });
          }
        }
        break;
      }
      case "track": {
        const tr = activeSel.data;
        const spdMs = tr.kind === "aircraft" ? tr.velocity : tr.velocity * KTS_TO_MS;
        const maxSec = tr.kind === "aircraft" ? MAX_AIR_EXTRAP_SEC : MAX_SEA_EXTRAP_SEC;
        const dr = deadReckon(tr.lat, tr.lon, tr.heading_deg, spdMs, tr.event_time, motionRefMs, maxSec);
        tone = "neutral";
        kicker = tr.kind === "vessel" ? "AIS VESSEL" : "OPENSKY TRACK";
        title = `${tr.label} (${tr.track_id})`;
        lat = tr.lat;
        lon = tr.lon;
        facts = [
          {
            label: "SPEED / HDG",
            value:
              tr.kind === "aircraft"
                ? `${Math.round(tr.velocity * 1.94384)} kt · ${Math.round(tr.heading_deg)}°`
                : `${tr.velocity.toFixed(1)} kn · ${Math.round(tr.heading_deg)}°`,
          },
          { label: "ALTITUDE", value: tr.kind === "aircraft" ? formatFlightLevel(tr.altitude_m) : "SURFACE" },
          { label: "PING AGE", value: formatAgeLabel(dr) },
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
        kicker = a.is_military ? "MILITARY ADS-B" : "CIVIL ADS-B";
        title = `${a.callsign ?? a.icao24} (${a.aircraft_type ?? "?"})`;
        lat = a.lat;
        lon = a.lon;
        facts = [
          { label: "REG / ICAO", value: `${a.registration ?? "—"} · ${a.icao24.toUpperCase()}` },
          { label: "ALT / GS", value: `${a.alt_baro_ft ?? "—"} ft · ${a.gs_kn?.toFixed(0) ?? "—"} kt` },
          { label: "NACp / SQK", value: `${a.nac_p ?? "—"} · ${a.squawk ?? "—"}` },
          { label: "PING AGE", value: formatAgeLabel(dr) },
        ];
        break;
      }
      case "orbit": {
        const o = activeSel.data;
        tone = "neutral";
        kicker = `ORBIT · ${o.constellation.toUpperCase()}`;
        title = `${o.name} (${o.norad_id})`;
        lat = o.lat;
        lon = o.lon;
        facts = [
          { label: "ALT / VEL", value: `${o.alt_km} km · ${o.vel_kms} km/s` },
          { label: "PROPAGATOR", value: o.tle_line1 && o.tle_line2 ? "SGP4 LIVE (1s)" : "SNAPSHOT" },
          { label: "EPOCH", value: formatUtcShort(o.epoch) },
        ];
        break;
      }
      case "entity": {
        const e = activeSel.data;
        tone = "neutral";
        kicker = e.entity_type.replaceAll("_", " ").toUpperCase();
        title = e.name;
        lat = e.lat;
        lon = e.lon;
        facts = [
          { label: "PRECISION", value: e.geo_precision.toUpperCase() },
          { label: "H3 R5", value: e.h3_r5 ?? "—" },
        ];
        matchNodeIds = [`entity:${e.entity_id}`];
        break;
      }
      case "event": {
        const e = activeSel.data;
        tone = e.severity && e.severity >= 75 ? "watch" : "neutral";
        kicker = `${e.source_id.toUpperCase()} · ${e.event_type}`;
        title = e.summary ?? e.logical_key;
        confidencePct = e.confidence !== null ? Math.round(e.confidence * 100) : null;
        lat = e.lat;
        lon = e.lon;
        facts = [
          { label: "VALID T_v", value: formatUtcShort(e.event_time) },
          { label: "PRECISION", value: e.geo_precision.toUpperCase() },
        ];
        matchNodeIds = [`event:${e.id}`];
        break;
      }
      default:
        return null;
    }

    if (matchNodeIds.length > 0 && graphData) {
      const idSet = new Set(matchNodeIds);
      const nodeMap = new Map(graphData.nodes.map((n) => [n.id, n]));
      for (const ge of graphData.edges) {
        const otherId = idSet.has(ge.source) ? ge.target : idSet.has(ge.target) ? ge.source : null;
        if (!otherId) continue;
        const other = nodeMap.get(otherId);
        if (!other) continue;
        linkedNames.push({
          label: other.label,
          relation: ge.relation,
          lat: other.lat,
          lon: other.lon,
        });
        if (linkedNames.length >= 4) break;
      }
    }

    return {
      kicker,
      title,
      tone,
      confidencePct,
      lat,
      lon,
      facts,
      linkedNames: linkedNames.slice(0, 4),
      sha256: extractSha(activeSel),
    };
  }, [activeSel, isAutoMode, graphData, conclusions, motionRefMs]);

  // Hide floating dossier when user explicitly opened full inspector or watchlist drawer
  if (inspectorOpen || watchlistOpen || !activeSel || !model) return null;

  const accent = toneColor(model.tone);

  return (
    <aside className="dossier-card" aria-label="Target dossier">
      <div className="dossier-accent-bar" style={{ background: accent }} />

      <div className="dossier-head">
        <span className="dossier-kicker" style={{ color: accent }}>
          {model.kicker}
        </span>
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
          <X size={13} strokeWidth={1.35} />
        </button>
      </div>

      <div className="dossier-title">{model.title}</div>

      {model.lat !== null && model.lon !== null && (
        <div className="dossier-coords mono">
          {model.lat.toFixed(4)}°, {model.lon.toFixed(4)}°
        </div>
      )}

      {model.confidencePct !== null && (
        <div className="dossier-conf">
          <div className="dossier-conf-row">
            <span>CONFIDENCE</span>
            <span className="mono">{model.confidencePct}%</span>
          </div>
          <div className="dossier-conf-track">
            <div
              className="dossier-conf-fill"
              style={{ width: `${model.confidencePct}%`, background: accent }}
            />
          </div>
        </div>
      )}

      <div className="dossier-facts">
        {model.facts.map((f) => (
          <div key={f.label} className="dossier-fact">
            <span className="dossier-fact-lbl">{f.label}</span>
            <span className="dossier-fact-val mono">{f.value}</span>
          </div>
        ))}
      </div>

      {model.linkedNames.length > 0 && (
        <div className="dossier-links">
          <span className="dossier-fact-lbl">LINKED ENTITIES</span>
          {model.linkedNames.map((lk, i) => (
            <button
              key={`${lk.label}-${i}`}
              type="button"
              className="dossier-link-row"
              onClick={() => {
                if (lk.lat !== null && lk.lon !== null) {
                  flyTo(lk.lat, lk.lon, 6.2, undefined, true);
                }
              }}
            >
              <span className="dossier-link-name">{lk.label}</span>
              <span className="dossier-link-rel mono">{lk.relation}</span>
            </button>
          ))}
        </div>
      )}

      <div className="dossier-actions">
        {model.lat !== null && model.lon !== null && (
          <button
            type="button"
            className="btn btn-xs"
            onClick={() => {
              if (autoAlert && isAutoMode) {
                onFocusAlert(autoAlert);
              } else {
                flyTo(model.lat as number, model.lon as number, 6.5, undefined, true);
              }
            }}
          >
            <Crosshair size={12} strokeWidth={1.35} />
            Focus
          </button>
        )}

        {model.sha256 ? (
          <button
            type="button"
            className="btn btn-xs btn-primary"
            onClick={() => {
              setSelection(activeSel, true);
              setInspectorTab("detail");
              setInspectorOpen(true);
              onInspectArtifact(model.sha256!);
            }}
          >
            <FileCode2 size={12} strokeWidth={1.35} />
            SHA-256
          </button>
        ) : (
          <button
            type="button"
            className="btn btn-xs btn-primary"
            onClick={() => {
              setSelection(activeSel, true);
              setInspectorTab("detail");
              setInspectorOpen(true);
            }}
          >
            Inspect
          </button>
        )}

        <button
          type="button"
          className="btn btn-xs"
          style={{ marginLeft: "auto" }}
          onClick={onOpenWatchlist}
        >
          <ListFilter size={12} strokeWidth={1.35} />
          Pulse
        </button>
      </div>
    </aside>
  );
}
