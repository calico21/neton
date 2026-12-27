import { useState } from "react";
import { Check, Copy, FileCode2, Loader2 } from "lucide-react";
import { formatBytes, formatUtcShort } from "../../lib/presets";
import { useTerminalStore } from "../../store/useTerminalStore";

export interface ArtifactRef {
  label: string;
  sha256: string;
  csvRow?: number;
  featureIndex?: number;
}

interface ProvenanceCardProps {
  refs: ArtifactRef[];
  onInspect: (sha256: string, opts?: { csvRow?: number; featureIndex?: number }) => void;
}

export function ProvenanceCard({ refs, onInspect }: ProvenanceCardProps) {
  const artifact = useTerminalStore((s) => s.artifact);
  const artifactLoading = useTerminalStore((s) => s.artifactLoading);
  const artifactError = useTerminalStore((s) => s.artifactError);
  const [copiedSha, setCopiedSha] = useState<string | null>(null);

  const validRefs = refs.filter((r) => /^[0-9a-f]{64}$/i.test(r.sha256));
  const uniqueRefs = validRefs.filter(
    (r, idx, arr) => arr.findIndex((x) => x.sha256 === r.sha256) === idx
  );

  if (uniqueRefs.length === 0) return null;

  const copySha = (sha: string) => {
    void navigator.clipboard?.writeText(sha);
    setCopiedSha(sha);
    window.setTimeout(() => setCopiedSha(null), 1600);
  };

  return (
    <div className="insp-card">
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
        <span className="eyebrow" style={{ display: "flex", alignItems: "center", gap: 5 }}>
          <FileCode2 size={12} color="#38bdf8" />
          Bronze SHA-256 Provenance ({uniqueRefs.length})
        </span>
      </div>

      <div style={{ display: "flex", flexDirection: "column", gap: 5 }}>
        {uniqueRefs.map((ref) => {
          const isLoaded = artifact?.artifact_id === ref.sha256;
          return (
            <div
              key={ref.sha256}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 6,
                padding: "6px 8px",
                borderRadius: 5,
                border: `1px solid ${isLoaded ? "var(--border-accent)" : "var(--border-subtle)"}`,
                background: isLoaded ? "rgba(56, 189, 248, 0.08)" : "rgba(4, 8, 15, 0.65)",
              }}
            >
              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={{ fontSize: 10.5, fontWeight: 500, color: "var(--text-primary)" }}>
                  {ref.label}
                </div>
                <div
                  className="mono"
                  style={{
                    fontSize: 9.5,
                    color: "var(--text-muted)",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                >
                  {ref.sha256.slice(0, 16)}…{ref.sha256.slice(-8)}
                </div>
              </div>
              <button
                type="button"
                className="btn btn-xs btn-icon"
                title="Copy full SHA-256 digest"
                onClick={() => copySha(ref.sha256)}
              >
                {copiedSha === ref.sha256 ? (
                  <Check size={11} color="#34d399" />
                ) : (
                  <Copy size={11} />
                )}
              </button>
              <button
                type="button"
                className="btn btn-xs btn-primary"
                onClick={() =>
                  onInspect(ref.sha256, {
                    csvRow: ref.csvRow,
                    featureIndex: ref.featureIndex,
                  })
                }
              >
                Inspect
              </button>
            </div>
          );
        })}
      </div>

      {artifactLoading && (
        <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 11, color: "var(--text-muted)" }}>
          <Loader2 size={13} className="spin" color="#38bdf8" />
          Verifying Bronze Zstd digest…
        </div>
      )}

      {artifactError && <div className="error-strip">{artifactError}</div>}

      {artifact && (
        <div style={{ display: "flex", flexDirection: "column", gap: 5, marginTop: 2 }}>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 5 }}>
            <span className="badge badge-cyan">{artifact.source_id}</span>
            <span className="badge">{formatBytes(artifact.raw_size_bytes)} raw</span>
            <span className="badge">{formatBytes(artifact.stored_size_bytes)} zstd</span>
            <span className="badge">{artifact.knowledge_mode}</span>
          </div>
          <div className="mono" style={{ fontSize: 9.5, color: "var(--text-muted)" }}>
            Ingested {formatUtcShort(artifact.ingested_at)}
            {artifact.snippet_truncated ? " · truncated preview (16 KiB)" : ""}
          </div>
          <pre className="raw-pre" style={{ maxHeight: 200 }}>
            {artifact.snippet}
          </pre>
        </div>
      )}
    </div>
  );
}
