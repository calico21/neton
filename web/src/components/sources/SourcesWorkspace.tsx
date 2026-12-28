import { useMemo, useState } from "react";
import { Database, Search } from "lucide-react";
import { domainColor, formatUtcShort } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";

export function SourcesWorkspace() {
  const sources = useTerminalStore((s) => s.sources);
  const connectorHealth = useTerminalStore((s) => s.connectorHealth);
  const signalDomains = useTerminalStore((s) => s.signalDomains);
  const contextConnectors = useTerminalStore((s) => s.contextConnectors);
  const signalGates = useTerminalStore((s) => s.signalGates);
  const optionalConnectors = useTerminalStore((s) => s.optionalConnectors);
  const plannedDomains = useTerminalStore((s) => s.plannedDomains);
  const intelFeed = useTerminalStore((s) => s.intelFeed);

  const [query, setQuery] = useState("");
  const [domainFilter, setDomainFilter] = useState("all");
  const [statusFilter, setStatusFilter] = useState("all");
  const [ncOnly, setNcOnly] = useState(false);

  const domains = useMemo(
    () => Array.from(new Set(sources.map((s) => s.domain))).sort(),
    [sources]
  );

  const stats = useMemo(() => {
    const ok = sources.filter((s) => s.last_run?.status === "ok").length;
    const authGated = sources.filter(
      (s) => s.missing_env_vars.length > 0 || s.operational_status === "auth_gated"
    ).length;
    const nc = sources.filter((s) => s.non_commercial_only).length;
    const degraded = sources.filter(
      (s) =>
        s.operational_status === "sunset" ||
        s.operational_status === "blocked" ||
        s.last_run?.status === "error"
    ).length;
    return { total: sources.length, ok, authGated, nc, degraded };
  }, [sources]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return sources.filter((s) => {
      if (domainFilter !== "all" && s.domain !== domainFilter) return false;
      if (ncOnly && !s.non_commercial_only) return false;
      if (statusFilter === "ok" && s.last_run?.status !== "ok") return false;
      if (
        statusFilter === "auth_gated" &&
        s.missing_env_vars.length === 0 &&
        s.operational_status !== "auth_gated"
      )
        return false;
      if (
        statusFilter === "degraded" &&
        s.operational_status !== "sunset" &&
        s.operational_status !== "blocked" &&
        s.last_run?.status !== "error"
      )
        return false;
      if (
        q &&
        !s.source_id.toLowerCase().includes(q) &&
        !s.display_name.toLowerCase().includes(q) &&
        !(s.notes ?? "").toLowerCase().includes(q)
      )
        return false;
      return true;
    });
  }, [sources, query, domainFilter, statusFilter, ncOnly]);

  const hb = intelFeed?.scheduler;

  return (
    <div className="workspace-page">
      {/* KPI Cards */}
      <div className="kpi-grid">
        <div className="kpi-card">
          <span className="eyebrow">Canonical Sources</span>
          <span className="kpi-value" style={{ color: "var(--text-primary)" }}>
            {stats.total}
          </span>
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            8 intelligence domains
          </span>
        </div>
        <div className="kpi-card">
          <span className="eyebrow">Last Run OK</span>
          <span className="kpi-value" style={{ color: "var(--sig-olive)" }}>
            {stats.ok}
          </span>
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            Verified live ingest
          </span>
        </div>
        <div className="kpi-card">
          <span className="eyebrow">Auth-Gated</span>
          <span className="kpi-value" style={{ color: "var(--sig-amber-soft)" }}>
            {stats.authGated}
          </span>
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            Env keys optional
          </span>
        </div>
        <div className="kpi-card">
          <span className="eyebrow">Non-Commercial</span>
          <span className="kpi-value" style={{ color: "var(--text-secondary)" }}>
            {stats.nc}
          </span>
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            License-restricted
          </span>
        </div>
        <div className="kpi-card">
          <span className="eyebrow">Sunset / Degraded</span>
          <span className="kpi-value" style={{ color: "var(--sig-critical-soft)" }}>
            {stats.degraded}
          </span>
          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            Honest status tracking
          </span>
        </div>
      </div>

      {/* Registry-Driven Signal Architecture Health */}
      {(signalDomains.length > 0 || connectorHealth.length > 0) && (() => {
        const votingDomains = signalDomains.filter(
          (d) => d.category === "voting" && !d.connectors.every((c) => c.is_optional)
        );
        const statusBadgeCls = (status: string) =>
          status === "LIVE"
            ? "badge-ok"
            : status === "WARMUP"
              ? "badge-warn"
              : status === "AUTH_MISSING" || status === "OPTIONAL_DISABLED" || status === "NOT_CONFIGURED"
                ? "badge-preview"
                : "badge-crit";

        return (
          <section className="panel-card" style={{ padding: "10px 12px", display: "flex", flexDirection: "column", gap: 8 }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
              <span className="eyebrow" style={{ color: "var(--text-secondary)" }}>
                Core Voting Domains ({votingDomains.length})
              </span>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                {votingDomains.map((dom) => (
                  <div
                    key={dom.domain}
                    style={{ display: "flex", alignItems: "center", gap: 4, flexWrap: "wrap" }}
                    title={dom.description}
                  >
                    <span className="badge mono" style={{ fontWeight: 600 }}>
                      {dom.domain}
                    </span>
                    {dom.connectors.filter((c) => !c.is_optional).map((ch) => (
                      <span
                        key={ch.connector}
                        className={`badge ${statusBadgeCls(ch.status)} mono`}
                        title={`${ch.label} · ${ch.role ?? ""} · ${ch.rows} rows · ${ch.baseline_days.toFixed(1)}d baseline`}
                      >
                        {ch.connector}: {ch.status}
                        {ch.baseline_days > 0 ? ` (${ch.baseline_days.toFixed(1)}d)` : ""}
                      </span>
                    ))}
                  </div>
                ))}
              </div>
            </div>

            <div style={{ display: "flex", gap: 16, flexWrap: "wrap", borderTop: "1px solid rgba(255,255,255,0.06)", paddingTop: 6 }}>
              {contextConnectors.length > 0 && (
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  <span className="eyebrow" style={{ color: "var(--text-muted)", fontSize: 9 }}>
                    Context (0 votes)
                  </span>
                  {contextConnectors.map((ch) => (
                    <span
                      key={ch.connector}
                      className={`badge ${statusBadgeCls(ch.status)} mono`}
                      title={`${ch.label} · ${ch.rows} rows`}
                    >
                      {ch.connector}: {ch.status}
                    </span>
                  ))}
                </div>
              )}

              {signalGates.length > 0 && (
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  <span className="eyebrow" style={{ color: "var(--text-muted)", fontSize: 9 }}>
                    Filter Gates (0 votes)
                  </span>
                  {signalGates.map((ch) => (
                    <span
                      key={ch.connector}
                      className={`badge ${statusBadgeCls(ch.status)} mono`}
                      title={`${ch.label} · ${ch.rows} rows · ${ch.baseline_days.toFixed(1)}d`}
                    >
                      {ch.connector}: {ch.status}
                      {ch.baseline_days > 0 ? ` (${ch.baseline_days.toFixed(1)}d)` : ""}
                    </span>
                  ))}
                </div>
              )}

              {optionalConnectors.length > 0 && (
                <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                  <span className="eyebrow" style={{ color: "var(--text-muted)", fontSize: 9 }}>
                    Optional
                  </span>
                  {optionalConnectors.map((ch) => (
                    <span
                      key={ch.connector}
                      className={`badge ${statusBadgeCls(ch.status)} mono`}
                      title={`${ch.label} · optional connector`}
                    >
                      {ch.connector}: {ch.status}
                    </span>
                  ))}
                </div>
              )}
            </div>

            {plannedDomains.length > 0 && (
              <details style={{ borderTop: "1px solid rgba(255,255,255,0.06)", paddingTop: 4 }}>
                <summary
                  className="mono"
                  style={{ fontSize: 10, color: "var(--text-muted)", cursor: "pointer", userSelect: "none" }}
                >
                  Planned Expansion Slots ({plannedDomains.length} · NOT_CONFIGURED)
                </summary>
                <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 6 }}>
                  {plannedDomains.map((pd) => (
                    <span
                      key={pd.domain}
                      className="badge badge-preview mono"
                      title={`${pd.description} · planned: ${pd.planned_sources.join(", ")}`}
                    >
                      {pd.domain}: NOT_CONFIGURED
                    </span>
                  ))}
                </div>
              </details>
            )}
          </section>
        );
      })()}

      {/* Scheduler Heartbeat Strip */}
      {hb && (
        <section className="panel-card" style={{ padding: "8px 12px" }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
            <span className="eyebrow" style={{ color: "var(--text-secondary)" }}>
              Scheduler Heartbeat · Updated {formatUtcShort(hb.updated_at)}
            </span>
            <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
              {Object.entries(hb.jobs).map(([job, info]) => (
                <span
                  key={job}
                  className={`badge ${info.status === "ok" ? "badge-ok" : "badge-warn"}`}
                  title={info.message}
                >
                  {job}: {info.status}
                </span>
              ))}
            </div>
          </div>
        </section>
      )}

      {/* Registry Table */}
      <section className="panel-card">
        <div className="panel-header">
          <span className="panel-title">
            <Database size={13} color="#9aa3ae" />
            53-Source Registry &amp; License Governance ({filtered.length})
          </span>
          <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
            <div style={{ position: "relative" }}>
              <Search
                size={12}
                color="#6c829d"
                style={{ position: "absolute", left: 8, top: 6 }}
              />
              <input
                className="time-input"
                style={{ width: 190, paddingLeft: 25 }}
                placeholder="Search source or notes…"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </div>
            <select
              className="select-compact"
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
            >
              <option value="all">All Status</option>
              <option value="ok">Last Run OK</option>
              <option value="auth_gated">Auth-Gated</option>
              <option value="degraded">Sunset / Error</option>
            </select>
            <button
              type="button"
              className={`btn btn-xs ${ncOnly ? "btn-active" : ""}`}
              onClick={() => setNcOnly((v) => !v)}
            >
              NC Only
            </button>
          </div>
        </div>

        {/* Domain Filter Pills */}
        <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
          <button
            type="button"
            className={`btn btn-xs ${domainFilter === "all" ? "btn-active" : ""}`}
            onClick={() => setDomainFilter("all")}
          >
            All Domains ({sources.length})
          </button>
          {domains.map((d) => (
            <button
              key={d}
              type="button"
              className={`btn btn-xs ${domainFilter === d ? "btn-active" : ""}`}
              onClick={() => setDomainFilter(d)}
            >
              <span
                style={{
                  width: 7,
                  height: 7,
                  borderRadius: "50%",
                  background: domainColor(d),
                }}
              />
              {d} ({sources.filter((s) => s.domain === d).length})
            </button>
          ))}
        </div>

        <div style={{ overflowX: "auto", maxHeight: 540 }}>
          <table className="data-table">
            <thead>
              <tr>
                <th>Source</th>
                <th>Domain / Ring</th>
                <th>License</th>
                <th>Lag</th>
                <th>Auth / Env</th>
                <th>Status / Last Run</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map((s) => {
                const runStatus = s.last_run?.status;
                const badgeCls =
                  runStatus === "ok"
                    ? "badge-ok"
                    : s.operational_status === "sunset" || runStatus === "error"
                    ? "badge-critical"
                    : "badge-warn";
                return (
                  <tr key={s.source_id}>
                    <td style={{ maxWidth: 320 }}>
                      <div style={{ fontWeight: 600, color: "var(--text-primary)" }}>
                        {s.display_name}
                      </div>
                      <div className="mono" style={{ fontSize: 9.5, color: "var(--text-secondary)" }}>
                        {s.source_id}
                      </div>
                      {s.notes && (
                        <div style={{ fontSize: 10, color: "var(--text-muted)", marginTop: 2 }}>
                          {s.notes.slice(0, 120)}
                          {s.notes.length > 120 ? "…" : ""}
                        </div>
                      )}
                    </td>
                    <td>
                      <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                        <span className="badge" style={{ width: "fit-content", color: domainColor(s.domain) }}>
                          {s.domain}
                        </span>
                        <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                          {s.ring}
                        </span>
                      </div>
                    </td>
                    <td>
                      <div style={{ display: "flex", flexWrap: "wrap", gap: 4 }}>
                        <span className="badge">{s.license_spdx}</span>
                        {s.non_commercial_only && <span className="badge badge-nc">NC</span>}
                        {!s.redistribution_allowed && (
                          <span className="badge badge-warn">NO-REDIST</span>
                        )}
                      </div>
                    </td>
                    <td className="mono" style={{ fontSize: 10.5, color: "var(--text-secondary)", whiteSpace: "nowrap" }}>
                      {s.expected_lag_sec >= 3600
                        ? `${(s.expected_lag_sec / 3600).toFixed(0)}h`
                        : `${s.expected_lag_sec}s`}
                    </td>
                    <td>
                      {s.missing_env_vars.length > 0 ? (
                        <div style={{ display: "flex", flexWrap: "wrap", gap: 3 }}>
                          {s.missing_env_vars.map((v) => (
                            <span key={v} className="badge badge-critical">
                              {v}
                            </span>
                          ))}
                        </div>
                      ) : (
                        <span className="mono" style={{ fontSize: 9.5, color: "var(--sig-olive)" }}>
                          {s.auth_env_vars.length > 0 ? "Key set" : "No key"}
                        </span>
                      )}
                    </td>
                    <td style={{ whiteSpace: "nowrap" }}>
                      <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                        <span className={`badge ${badgeCls}`} style={{ width: "fit-content" }}>
                          {runStatus ?? s.operational_status}
                        </span>
                        {s.last_run && (
                          <span className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
                            {s.last_run.rows_written} rows · {s.last_run.duration_ms}ms
                          </span>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
