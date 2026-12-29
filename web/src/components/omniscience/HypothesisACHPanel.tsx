import { FileCheck2, ShieldAlert, X } from "lucide-react";
import { useState } from "react";
import {
  fetchV4Artifact,
  type V4ArtifactResponse,
  type V4DossierResponse,
} from "../../api/v4";

const HMM_STATE_ORDER = [
  "S0_PEACE_BASELINE",
  "S1_LOGISTICS_STAGING",
  "S2_SHAPING_EW_ISR",
  "S3_IMMINENT_EXECUTION",
  "S4_BLUFF_DEESCALATION",
] as const;

interface HypothesisACHPanelProps {
  dossier: V4DossierResponse | null;
  aoiId: string;
  onAoiChange: (aoi: string) => void;
  availableAois: string[];
}

function renderHighlightedSnippet(snippet: string, quote: string | null) {
  if (!quote || quote.length < 4) {
    return <span>{snippet}</span>;
  }
  const idx = snippet.toLowerCase().indexOf(quote.toLowerCase());
  if (idx < 0) {
    return <span>{snippet}</span>;
  }
  return (
    <>
      <span>{snippet.slice(0, idx)}</span>
      <mark
        style={{
          background: "rgba(224,178,98,0.28)",
          color: "#fff4d6",
          borderRadius: 2,
          padding: "0 2px",
        }}
      >
        {snippet.slice(idx, idx + quote.length)}
      </mark>
      <span>{snippet.slice(idx + quote.length)}</span>
    </>
  );
}

export function HypothesisACHPanel({
  dossier,
  aoiId,
  onAoiChange,
  availableAois,
}: HypothesisACHPanelProps) {
  const [artifact, setArtifact] = useState<V4ArtifactResponse | null>(null);
  const [activeQuote, setActiveQuote] = useState<string | null>(null);
  const [artLoading, setArtLoading] = useState(false);
  const [artError, setArtError] = useState<string | null>(null);

  const inspectArtifact = async (artifactId: string, quote?: string) => {
    setArtLoading(true);
    setArtError(null);
    setActiveQuote(quote ?? null);
    try {
      const res = await fetchV4Artifact(artifactId);
      setArtifact(res);
    } catch (err) {
      setArtError(err instanceof Error ? err.message : "Failed to load artifact");
      setArtifact(null);
    } finally {
      setArtLoading(false);
    }
  };

  const p = dossier?.posterior;
  const regimeColor =
    p?.hawkes_regime === "NEAR_CRITICAL"
      ? "var(--sig-critical-soft)"
      : p?.hawkes_regime === "SELF_EXCITING"
        ? "var(--sig-amber-soft)"
        : "#4ade80";

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 8,
        padding: 10,
        background: "var(--bg-panel-glass)",
        border: "1px solid var(--border-default)",
        borderRadius: 6,
        height: "100%",
        overflowY: "auto",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          <ShieldAlert size={12} color="var(--text-primary)" />
          <span className="mono" style={{ fontSize: 10, letterSpacing: "0.06em" }}>
            BAYESIAN POSTERIOR &amp; ACH
          </span>
        </div>
        <select
          className="mono"
          value={aoiId}
          onChange={(e) => onAoiChange(e.target.value)}
          style={{
            background: "var(--bg-input)",
            border: "1px solid var(--border-default)",
            borderRadius: 4,
            fontSize: 9.5,
            padding: "2px 6px",
            color: "var(--text-primary)",
          }}
        >
          {availableAois.map((a) => (
            <option key={a} value={a}>
              {a}
            </option>
          ))}
        </select>
      </div>

      {p && (
        <>
          {/* Stochastic State Metrics */}
          <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: 4 }}>
            <div style={{ padding: 5, borderRadius: 4, border: "1px solid var(--border-subtle)" }}>
              <div className="mono" style={{ fontSize: 8.5, color: "var(--text-muted)" }}>
                BOCPD CP
              </div>
              <div className="mono" style={{ fontSize: 12, color: "var(--text-primary)" }}>
                {p.bocpd_cp_prob.toFixed(3)}
              </div>
            </div>
            <div style={{ padding: 5, borderRadius: 4, border: "1px solid var(--border-subtle)" }}>
              <div className="mono" style={{ fontSize: 8.5, color: "var(--text-muted)" }}>
                HAWKES ρ
              </div>
              <div className="mono" style={{ fontSize: 12, color: regimeColor }}>
                {p.hawkes_branching_ratio.toFixed(2)}
              </div>
              <div className="mono" style={{ fontSize: 8, color: regimeColor }}>
                {p.hawkes_regime}
              </div>
            </div>
            <div style={{ padding: 5, borderRadius: 4, border: "1px solid var(--border-subtle)" }}>
              <div className="mono" style={{ fontSize: 8.5, color: "var(--text-muted)" }}>
                CONFORMAL
              </div>
              <div className="mono" style={{ fontSize: 11, color: "var(--text-primary)" }}>
                [{p.conformal_interval_low.toFixed(2)}, {p.conformal_interval_high.toFixed(2)}]
              </div>
            </div>
            <div style={{ padding: 5, borderRadius: 4, border: "1px solid var(--border-subtle)" }}>
              <div className="mono" style={{ fontSize: 8.5, color: "var(--text-muted)" }}>
                ENTROPY H
              </div>
              <div className="mono" style={{ fontSize: 12, color: "var(--text-primary)" }}>
                {p.contradiction_entropy_H.toFixed(3)}
              </div>
            </div>
          </div>

          {/* 5-state EscalationHMM bars */}
          <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
            <div
              className="mono"
              style={{
                display: "flex",
                justifyContent: "space-between",
                fontSize: 9,
                color: "var(--text-muted)",
              }}
            >
              <span>ESCALATION HMM (FORWARD-ONLY)</span>
              <span>{p.data_coverage_tag}</span>
            </div>
            {HMM_STATE_ORDER.map((st) => {
              const prob = p.hmm_state_probs[st] ?? 0;
              const isDom = p.dominant_state === st;
              return (
                <div
                  key={st}
                  className="mono"
                  style={{
                    display: "grid",
                    gridTemplateColumns: "130px 1fr 38px",
                    alignItems: "center",
                    gap: 6,
                    fontSize: 9,
                  }}
                >
                  <span style={{ color: isDom ? "var(--text-primary)" : "var(--text-muted)" }}>
                    {st}
                  </span>
                  <div style={{ height: 5, background: "rgba(255,255,255,0.06)", borderRadius: 2 }}>
                    <div
                      style={{
                        width: `${Math.max(1, prob * 100)}%`,
                        height: "100%",
                        borderRadius: 2,
                        background: st.startsWith("S3")
                          ? "var(--sig-critical)"
                          : st.startsWith("S2")
                            ? "var(--sig-amber)"
                            : isDom
                              ? "#e6eaf0"
                              : "#5a6578",
                      }}
                    />
                  </div>
                  <span style={{ textAlign: "right", color: "var(--text-secondary)" }}>
                    {(prob * 100).toFixed(1)}%
                  </span>
                </div>
              );
            })}
          </div>
        </>
      )}

      {/* H1/H2/H3 ACH Matrix */}
      {dossier && (
        <>
          <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            <div
              className="mono"
              style={{
                display: "flex",
                justifyContent: "space-between",
                fontSize: 9.5,
                color: "var(--text-muted)",
              }}
            >
              <span>ACH MATRIX (H1 / H2 / H3)</span>
              <span>{dossier.source_mode}</span>
            </div>
            {dossier.hypotheses.map((h) => (
              <div
                key={h.hypothesis_code}
                style={{
                  padding: "6px 7px",
                  borderRadius: 4,
                  border: "1px solid var(--border-subtle)",
                  background: "rgba(8,10,14,0.45)",
                  fontSize: 10.5,
                }}
              >
                <div
                  className="mono"
                  style={{
                    fontSize: 9.5,
                    color: h.hypothesis_code.startsWith("H1")
                      ? "var(--sig-critical-soft)"
                      : h.hypothesis_code.startsWith("H2")
                        ? "var(--sig-amber-soft)"
                        : "var(--text-primary)",
                    marginBottom: 2,
                  }}
                >
                  {h.hypothesis_code}
                </div>
                <div style={{ color: "var(--text-secondary)", fontSize: 10.5 }}>{h.summary}</div>
              </div>
            ))}
          </div>

          {/* Disconfirming Observables */}
          <div
            style={{
              padding: "6px 7px",
              borderRadius: 4,
              border: "1px solid var(--border-subtle)",
              background: "rgba(8,10,14,0.35)",
            }}
          >
            <div className="mono" style={{ fontSize: 9, color: "var(--text-muted)", marginBottom: 3 }}>
              DISCONFIRMING OBSERVABLES (6H–24H)
            </div>
            {dossier.disconfirming_observables.map((obs, idx) => (
              <div key={idx} style={{ fontSize: 10, color: "var(--text-secondary)" }}>
                • {obs}
              </div>
            ))}
          </div>

          {/* Verified Quotes — click to inspect raw SHA-256 Bronze artifact */}
          <div>
            <div
              className="mono"
              style={{ fontSize: 9.5, color: "var(--text-muted)", marginBottom: 4 }}
            >
              GROUNDED BRONZE PROVENANCE ({dossier.verified_quotes.length})
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
              {dossier.verified_quotes.slice(0, 5).map((q, idx) => (
                <button
                  key={`${q.artifact_id}-${idx}`}
                  type="button"
                  onClick={() => void inspectArtifact(q.artifact_id, q.verbatim_quote)}
                  style={{
                    textAlign: "left",
                    padding: "5px 7px",
                    borderRadius: 4,
                    border: "1px solid var(--border-subtle)",
                    background: "var(--bg-hover)",
                    display: "flex",
                    flexDirection: "column",
                    gap: 2,
                  }}
                >
                  <div
                    className="mono"
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      fontSize: 9,
                      color: "#4ade80",
                    }}
                  >
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                      <FileCheck2 size={10} />
                      {q.artifact_id.slice(0, 12)}…
                    </span>
                    <span style={{ color: "var(--text-muted)" }}>
                      {q.predicate ?? q.channel ?? "verified"}
                    </span>
                  </div>
                  <div style={{ fontSize: 10, color: "var(--text-secondary)" }}>
                    “{q.verbatim_quote.slice(0, 110)}”
                  </div>
                </button>
              ))}
            </div>
          </div>
        </>
      )}

      {/* Raw Bronze Artifact Verification Drawer */}
      {(artifact || artLoading || artError) && (
        <div
          style={{
            padding: 8,
            borderRadius: 4,
            border: "1px solid rgba(74,222,128,0.35)",
            background: "rgba(7,10,14,0.95)",
          }}
        >
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              marginBottom: 4,
            }}
          >
            <span className="mono" style={{ fontSize: 9.5, color: "#4ade80" }}>
              {artLoading
                ? "VERIFYING SHA-256…"
                : artError
                  ? "ARTIFACT ERROR"
                  : `SHA-256 VERIFIED · ${artifact?.source_id}`}
            </span>
            <button
              type="button"
              onClick={() => {
                setArtifact(null);
                setArtError(null);
              }}
              style={{ background: "transparent", border: "none", color: "var(--text-muted)" }}
            >
              <X size={11} />
            </button>
          </div>
          {artError && (
            <div className="mono" style={{ fontSize: 9.5, color: "var(--sig-critical-soft)" }}>
              {artError}
            </div>
          )}
          {artifact && (
            <pre
              className="mono"
              style={{
                margin: 0,
                maxHeight: 140,
                overflow: "auto",
                whiteSpace: "pre-wrap",
                fontSize: 9,
                color: "var(--text-secondary)",
                lineHeight: 1.4,
              }}
            >
              {renderHighlightedSnippet(artifact.snippet.slice(0, 2000), activeQuote)}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}
