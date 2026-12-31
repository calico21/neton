import type {
  AssetMasksGeoJson,
  BundleManifest,
  ChipManifestPayload,
  GlobalAtlasPayload,
  GraphCausalPayload,
  HazardsPayload,
  LiveLayersPayload,
  MarketShadowPayload,
  NetonBundle,
  PassesPayload,
  RoiDetectionsPayload,
  RoisPayload,
  SensorHealthPayload,
  SubseaCablesPayload,
  SurpriseEventsPayload,
  TlesPayload,
  VisionDetectionsGeoJson,
  VisionSummaryPayload,
} from "./types";

export function getDataBaseUrl(): string {
  const configured = process.env.NEXT_PUBLIC_DATA_BASE_URL?.trim();
  if (configured) {
    return configured.replace(/\/+$/, "");
  }
  return "/data_snapshot";
}

export function resolveArtifactUrl(relPath: string): string {
  const clean = relPath.replace(/^\/+/, "");
  if (clean.includes("..")) {
    throw new Error(`Unsafe artifact path: ${relPath}`);
  }
  return `${getDataBaseUrl()}/${clean}`;
}

async function fetchJsonOrNull<T>(relPath: string): Promise<T | null> {
  try {
    const res = await fetch(resolveArtifactUrl(relPath), {
      cache: "no-store",
    });
    if (!res.ok) return null;
    return (await res.json()) as T;
  } catch {
    return null;
  }
}

export async function loadNetonBundle(): Promise<NetonBundle> {
  const [
    manifest,
    rois,
    tles,
    passes,
    chips,
    surprise,
    graph,
    layers,
    health,
    market,
    assetMasks,
    visionDetections,
    visionSummary,
  ] = await Promise.all([
    fetchJsonOrNull<BundleManifest>("manifest.json"),
    fetchJsonOrNull<RoisPayload>("rois.json"),
    fetchJsonOrNull<TlesPayload>("tles.json"),
    fetchJsonOrNull<PassesPayload>("passes.json"),
    fetchJsonOrNull<ChipManifestPayload>("chip_manifest.json"),
    fetchJsonOrNull<SurpriseEventsPayload>("surprise_events.json"),
    fetchJsonOrNull<GraphCausalPayload>("graph_causal.json"),
    fetchJsonOrNull<LiveLayersPayload>("live_layers.json"),
    fetchJsonOrNull<SensorHealthPayload>("sensor_health.json"),
    fetchJsonOrNull<MarketShadowPayload>("market_shadow.json"),
    fetchJsonOrNull<AssetMasksGeoJson>("asset_masks.geojson"),
    fetchJsonOrNull<VisionDetectionsGeoJson>("vision_detections.geojson"),
    fetchJsonOrNull<VisionSummaryPayload>("vision_summary.json"),
  ]);

  return {
    manifest,
    rois,
    tles,
    passes,
    chips,
    surprise,
    graph,
    layers,
    health,
    market,
    assetMasks,
    visionDetections,
    visionSummary,
  };
}

export async function loadRoiDetections(roiId: string): Promise<RoiDetectionsPayload | null> {
  if (!/^[a-z0-9_]+$/i.test(roiId)) return null;
  return fetchJsonOrNull<RoiDetectionsPayload>(`detections/${roiId}.json`);
}

export async function loadGlobalAtlas(): Promise<GlobalAtlasPayload | null> {
  try {
    const res = await fetch("/global_atlas.json", { cache: "no-store" });
    if (!res.ok) return null;
    return (await res.json()) as GlobalAtlasPayload;
  } catch {
    return null;
  }
}

export async function loadSubseaCables(): Promise<SubseaCablesPayload | null> {
  try {
    const res = await fetch("/api/live/subsea");
    if (res.ok) return (await res.json()) as SubseaCablesPayload;
  } catch {
    // fallback below
  }
  try {
    const res = await fetch("/subsea_cables.json");
    if (!res.ok) return null;
    return (await res.json()) as SubseaCablesPayload;
  } catch {
    return null;
  }
}

export async function loadHazards(tvCutoff?: string | null): Promise<HazardsPayload | null> {
  const qs = tvCutoff ? `?tv=${encodeURIComponent(tvCutoff)}` : "";
  try {
    const res = await fetch(`/api/live/hazards${qs}`);
    if (res.ok) return (await res.json()) as HazardsPayload;
  } catch {
    // fallback below
  }
  try {
    const res = await fetch("/hazards_snapshot.json");
    if (!res.ok) return null;
    const raw = (await res.json()) as HazardsPayload;
    if (tvCutoff) {
      const tvMs = Date.parse(tvCutoff);
      if (Number.isFinite(tvMs)) {
        const filtered = raw.events.filter((e) => Date.parse(e.time_utc) <= tvMs);
        return { ...raw, status: "DEGRADED", count: filtered.length, events: filtered };
      }
    }
    return { ...raw, status: "DEGRADED" };
  } catch {
    return null;
  }
}

export function formatUtcShort(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 19);
  return d.toISOString().replace("T", " ").slice(0, 19) + "Z";
}

export function formatRelativeAge(iso: string | null | undefined, nowMs = Date.now()): string {
  if (!iso) return "N/A";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "N/A";
  const diffS = Math.max(0, Math.round((nowMs - d.getTime()) / 1000));
  if (diffS < 60) return `${diffS}s`;
  if (diffS < 3600) return `${Math.round(diffS / 60)}m`;
  if (diffS < 86400) return `${(diffS / 3600).toFixed(1)}h`;
  return `${(diffS / 86400).toFixed(1)}d`;
}
