import { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Bookmark as BookmarkIcon,
  Compass,
  Database,
  Globe2,
  Loader2,
  Network,
  Search,
  ShieldAlert,
  X,
} from "lucide-react";
import { CAMERA_PRESETS, formatUtcShort } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";
import type { Bookmark, EntitySearchResponse, FusionAlert } from "../../types/api";

interface CommandPaletteProps {
  onJumpBookmark: (bm: Bookmark) => void;
  onFocusAlert: (al: FusionAlert) => void;
  onLoadEntityDetail: (entityId: string) => void;
}

export function CommandPalette({
  onJumpBookmark,
  onFocusAlert,
  onLoadEntityDetail,
}: CommandPaletteProps) {
  const open = useTerminalStore((s) => s.commandPaletteOpen);
  const setOpen = useTerminalStore((s) => s.setCommandPaletteOpen);
  const setWorkspace = useTerminalStore((s) => s.setWorkspace);
  const setSelectedAoi = useTerminalStore((s) => s.setSelectedAoi);
  const setGlobalScope = useTerminalStore((s) => s.setGlobalScope);
  const setViewState = useTerminalStore((s) => s.setViewState);
  const setSelection = useTerminalStore((s) => s.setSelection);
  const flyTo = useTerminalStore((s) => s.flyTo);
  const alerts = useTerminalStore((s) => s.alerts);
  const health = useTerminalStore((s) => s.health);
  const graphData = useTerminalStore((s) => s.graphData);
  const sdnCount = graphData?.stats.sanctions_summary.total_entries ?? 0;
  const lockTk = useTerminalStore((s) => s.lockTk);
  const tV = useTerminalStore((s) => s.tV);
  const tK = useTerminalStore((s) => s.tK);
  const effectiveTk = lockTk ? tV : tK;

  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [remote, setRemote] = useState<EntitySearchResponse | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (open) {
      setTimeout(() => inputRef.current?.focus(), 30);
    } else {
      setQuery("");
      setRemote(null);
    }
  }, [open]);

  useEffect(() => {
    if (!open || query.trim().length < 2) {
      setRemote(null);
      setLoading(false);
      return;
    }
    const ctrl = new AbortController();
    const timer = window.setTimeout(async () => {
      setLoading(true);
      try {
        const res = await fetch(
          `/api/entities/search?q=${encodeURIComponent(query.trim())}&t_k=${encodeURIComponent(effectiveTk)}&limit=25`,
          { signal: ctrl.signal }
        );
        if (res.ok) {
          setRemote((await res.json()) as EntitySearchResponse);
        }
      } catch {
        // ignore abort
      } finally {
        setLoading(false);
      }
    }, 180);
    return () => {
      window.clearTimeout(timer);
      ctrl.abort();
    };
  }, [open, query, effectiveTk]);

  const ql = query.trim().toLowerCase();

  const matchingPresets = useMemo(
    () => CAMERA_PRESETS.filter((p) => !ql || p.label.toLowerCase().includes(ql) || p.id.toLowerCase().includes(ql)),
    [ql]
  );

  const matchingAlerts = useMemo(
    () =>
      alerts
        .filter(
          (a) =>
            !ql ||
            a.title.toLowerCase().includes(ql) ||
            a.alert_type.toLowerCase().includes(ql) ||
            (a.summary ?? "").toLowerCase().includes(ql)
        )
        .slice(0, 6),
    [alerts, ql]
  );

  const matchingBookmarks = useMemo(
    () =>
      (health?.timeline_bookmarks ?? []).filter(
        (b) => !ql || b.label.toLowerCase().includes(ql) || b.aoi_id.toLowerCase().includes(ql)
      ),
    [health, ql]
  );

  if (!open) return null;

  return (
    <div className="modal-backdrop" onClick={() => setOpen(false)}>
      <div className="palette-box" onClick={(e) => e.stopPropagation()} role="dialog" aria-label="Command and entity search palette">
        <div className="palette-input-row">
          <Search size={18} color="#38bdf8" />
          <input
            ref={inputRef}
            className="palette-input"
            placeholder={
              sdnCount > 0
                ? `Search entities (NVIDIA, Algeciras), CIK, LEI, MMSI, or ${sdnCount.toLocaleString("en-US")} OFAC SDN…`
                : "Search entities (NVIDIA, Algeciras), CIK, LEI, MMSI, or OFAC SDN…"
            }
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          {loading && <Loader2 size={15} className="spin" color="#38bdf8" />}
          <button type="button" className="btn btn-xs btn-icon" onClick={() => setOpen(false)} aria-label="Close search">
            <X size={13} />
          </button>
        </div>

        <div className="palette-results">
          {/* Live Entity Matches */}
          {remote && remote.entities.length > 0 && (
            <div>
              <div className="eyebrow" style={{ padding: "4px 10px" }}>
                Indexed Entities ({remote.entities.length})
              </div>
              {remote.entities.map((ent) => (
                <button
                  key={ent.entity_id}
                  type="button"
                  className="palette-item"
                  onClick={() => {
                    onLoadEntityDetail(ent.entity_id);
                    if (ent.lat !== null && ent.lon !== null) {
                      setSelection(
                        {
                          kind: "entity",
                          data: {
                            entity_id: ent.entity_id,
                            entity_type: ent.entity_type,
                            name: ent.name,
                            aoi_id: null,
                            lat: ent.lat,
                            lon: ent.lon,
                            h3_r5: null,
                            geo_precision: "point",
                            artifact_id: null,
                            identifiers: ent.identifiers,
                          },
                        },
                        true
                      );
                      flyTo(ent.lat, ent.lon, 8.0, undefined, true);
                    } else {
                      setSelection(
                        {
                          kind: "graph_node",
                          data: {
                            id: `entity:${ent.entity_id}`,
                            kind: ent.entity_type === "company" ? "company" : "entity",
                            group: ent.sanctioned ? "sanctions" : "corporate",
                            label: ent.name,
                            sublabel: ent.entity_type,
                            severity: ent.sanctioned ? "critical" : "info",
                            score: null,
                            lat: null,
                            lon: null,
                            suppressed_reason: null,
                            artifact_id: null,
                            ingested_at: null,
                            meta: {
                              entity_id: ent.entity_id,
                              entity_type: ent.entity_type,
                              sanctioned: ent.sanctioned,
                              identifiers: ent.identifiers,
                            },
                          },
                        },
                        true
                      );
                      setWorkspace("graph");
                    }
                    setOpen(false);
                  }}
                >
                  <div style={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                      <span style={{ fontWeight: 500, color: "var(--text-primary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                        {ent.name}
                      </span>
                      {ent.sanctioned && <span className="badge badge-critical">SANCTIONED</span>}
                    </div>
                    <div style={{ display: "flex", gap: 5, flexWrap: "wrap" }}>
                      <span className="badge">{ent.entity_type}</span>
                      {ent.identifiers.slice(0, 3).map((id, i) => (
                        <span key={`${id.scheme}-${i}`} className="badge badge-cyan">
                          {id.scheme}: {id.value}
                        </span>
                      ))}
                    </div>
                  </div>
                  <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)", flexShrink: 0 }}>
                    {ent.lat !== null ? "Globe ↗" : "Graph ↗"}
                  </span>
                </button>
              ))}
            </div>
          )}

          {/* Live OFAC SDN Matches */}
          {remote && remote.sanctions.length > 0 && (
            <div>
              <div className="eyebrow" style={{ padding: "4px 10px", color: "#fda4af" }}>
                OFAC SDN Sanctions Hits ({remote.sanctions.length})
              </div>
              {remote.sanctions.map((s) => (
                <button
                  key={s.entry_key}
                  type="button"
                  className="palette-item"
                  onClick={() => {
                    setSelection({ kind: "sanction", data: s }, true);
                    setWorkspace("graph");
                    setOpen(false);
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 9, minWidth: 0 }}>
                    <ShieldAlert size={15} color="#f43f5e" style={{ flexShrink: 0 }} />
                    <div style={{ display: "flex", flexDirection: "column", minWidth: 0 }}>
                      <span style={{ fontWeight: 500, color: "#ffe4e6", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                        {s.caption}
                      </span>
                      <span className="mono" style={{ fontSize: 10, color: "var(--text-muted)" }}>
                        {s.authority ?? s.dataset} · {s.schema_type}
                        {s.programs.length > 0
                          ? ` · ${s.programs[0].length > 42 ? `${s.programs[0].slice(0, 41)}…` : s.programs[0]}`
                          : ""}
                      </span>
                    </div>
                  </div>
                  <span className="badge badge-critical">SDN</span>
                </button>
              ))}
            </div>
          )}

          {/* Active Fusion Alerts */}
          {matchingAlerts.length > 0 && (
            <div>
              <div className="eyebrow" style={{ padding: "4px 10px" }}>
                Fusion Alerts
              </div>
              {matchingAlerts.map((al) => (
                <button
                  key={al.id}
                  type="button"
                  className="palette-item"
                  onClick={() => {
                    onFocusAlert(al);
                    setOpen(false);
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 9, minWidth: 0 }}>
                    <AlertTriangle
                      size={14}
                      color={al.severity === "critical" ? "#f43f5e" : "#fbbf24"}
                      style={{ flexShrink: 0 }}
                    />
                    <span style={{ color: "var(--text-primary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                      {al.title}
                    </span>
                  </div>
                  <span className={`badge badge-${al.severity}`}>{Math.round(al.score)}</span>
                </button>
              ))}
            </div>
          )}

          {/* Quick Workspaces */}
          {!ql && (
            <div>
              <div className="eyebrow" style={{ padding: "4px 10px" }}>
                Workspaces
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(2, 1fr)", gap: 4, padding: "0 4px" }}>
                {([
                  ["globe", "Spatial Globe Terminal", Globe2, "1"],
                  ["graph", "Link Analysis Graph", Network, "2"],
                  ["signals", "Signals, Alerts & Macro", Activity, "3"],
                  ["sources", "53-Source Registry", Database, "4"],
                ] as const).map(([id, lbl, Icon, key]) => (
                  <button
                    key={id}
                    type="button"
                    className="palette-item"
                    onClick={() => {
                      setWorkspace(id);
                      setOpen(false);
                    }}
                  >
                    <span style={{ display: "flex", alignItems: "center", gap: 8, color: "var(--text-primary)" }}>
                      <Icon size={14} color="#38bdf8" />
                      {lbl}
                    </span>
                    <span className="kbd-hint">{key}</span>
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* Camera Presets */}
          {matchingPresets.length > 0 && (
            <div>
              <div className="eyebrow" style={{ padding: "4px 10px" }}>
                AOI &amp; Camera Presets
              </div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 5, padding: "2px 8px" }}>
                {matchingPresets.map((p) => (
                  <button
                    key={p.id}
                    type="button"
                    className="btn btn-xs"
                    onClick={() => {
                      setWorkspace("globe");
                      setSelectedAoi(p.aoi);
                      setGlobalScope(p.global);
                      setViewState(p.view);
                      setOpen(false);
                    }}
                  >
                    <Compass size={11} color="#38bdf8" />
                    {p.label}
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* Bookmarks */}
          {matchingBookmarks.length > 0 && (
            <div>
              <div className="eyebrow" style={{ padding: "4px 10px" }}>
                Data Bookmarks
              </div>
              {matchingBookmarks.slice(0, 5).map((bm) => (
                <button
                  key={bm.id}
                  type="button"
                  className="palette-item"
                  onClick={() => {
                    onJumpBookmark(bm);
                    setOpen(false);
                  }}
                >
                  <span style={{ display: "flex", alignItems: "center", gap: 8, color: "var(--text-secondary)", minWidth: 0 }}>
                    <BookmarkIcon size={13} color="#fbbf24" style={{ flexShrink: 0 }} />
                    <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                      {bm.label}
                    </span>
                  </span>
                  <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)", flexShrink: 0 }}>
                    {formatUtcShort(bm.t_v)}
                  </span>
                </button>
              ))}
            </div>
          )}

          {ql.length >= 2 &&
            !loading &&
            (!remote || (remote.entities.length === 0 && remote.sanctions.length === 0)) &&
            matchingAlerts.length === 0 &&
            matchingPresets.length === 0 && (
              <div className="empty-state">No matches found for “{query}” at T_k cutoff.</div>
            )}
        </div>
      </div>
    </div>
  );
}
