import { NextRequest, NextResponse } from "next/server";
import fs from "node:fs/promises";
import path from "node:path";
import {
  assertSafeExternalUrl,
  rejectArbitraryUrlQueryParam,
} from "@/lib/ssrf_guard";
import type { LayerItem, LiveLayerSnapshot } from "@/lib/types";

export const runtime = "nodejs";

async function fetchPortWatch(): Promise<LiveLayerSnapshot> {
  const fetchedAt = new Date().toISOString();
  const url =
    "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/Daily_Chokepoints_Data/FeatureServer/0/query?where=1%3D1&outFields=portid,portname,date,n_total,n_tanker,n_container&orderByFields=date%20DESC&resultRecordCount=40&f=json";
  try {
    const safe = assertSafeExternalUrl(url);
    const res = await fetch(safe.toString(), { signal: AbortSignal.timeout(6000) });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const feats = Array.isArray(data?.features) && !data?.error ? data.features : [];
    const coords: Record<string, [number, number]> = {
      hormuz: [26.566, 56.25],
      suez: [30.33, 32.35],
      bab: [12.583, 43.333],
      malacca: [1.22, 103.85],
      panama: [9.12, -79.92],
      bosporus: [41.12, 29.06],
      gibraltar: [35.98, -5.5],
      taiwan: [22.61, 120.23],
      cape: [-34.35, 18.47],
      danish: [55.7, 12.6],
    };
    const items: LayerItem[] = [];
    const seen = new Set<string>();
    for (const f of feats) {
      const a = f?.attributes || {};
      const pname = String(a.portname || a.portid || "");
      const key = Object.keys(coords).find((k) => pname.toLowerCase().includes(k));
      if (!key || seen.has(key)) continue;
      seen.add(key);
      const [lat, lon] = coords[key];
      const ts =
        typeof a.date === "number"
          ? new Date(a.date).toISOString()
          : typeof a.date === "string" && a.date.length >= 10
            ? `${a.date.slice(0, 10)}T00:00:00Z`
            : fetchedAt;
      items.push({
        item_id: `pw_${key}`,
        lat,
        lon,
        label: `${pname}: ${a.n_total ?? "?"} vessels/d`,
        severity: Math.min(1, Number(a.n_total || 0) / 200),
        timestamp_utc: ts,
        meta: {
          n_total: Number(a.n_total ?? 0),
          n_tanker: Number(a.n_tanker ?? 0),
          n_container: Number(a.n_container ?? 0),
        },
      });
    }
    return {
      layer_id: "portwatch",
      label: "IMF PortWatch Chokepoints",
      status: items.length > 0 ? "OK" : data?.error?.code === 429 ? "RATE_LIMITED" : "DEGRADED",
      fetched_at_utc: fetchedAt,
      age_s: 0,
      cadence_hint: "Daily (Tuesday-lagged)",
      item_count: items.length,
      source_url: "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/Daily_Chokepoints_Data",
      note:
        items.length > 0
          ? "Live ArcGIS query"
          : data?.error?.message
            ? `ArcGIS ${data.error.code}: ${String(data.error.message)}`
            : "No features returned",
      items,
    };
  } catch {
    return {
      layer_id: "portwatch",
      label: "IMF PortWatch Chokepoints",
      status: "DEGRADED",
      fetched_at_utc: fetchedAt,
      age_s: 0,
      cadence_hint: "Daily (Tuesday-lagged)",
      item_count: 0,
      source_url: "https://services9.arcgis.com",
      note: "Upstream unavailable",
      items: [],
    };
  }
}

async function fetchAdsbHormuz(): Promise<LiveLayerSnapshot> {
  const fetchedAt = new Date().toISOString();
  const url = "https://api.adsb.lol/v2/lat/26.566/lon/56.25/dist/250";
  try {
    const safe = assertSafeExternalUrl(url);
    const res = await fetch(safe.toString(), { signal: AbortSignal.timeout(5000) });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const ac = Array.isArray(data?.ac) ? data.ac.slice(0, 80) : [];
    const items: LayerItem[] = ac
      .filter((a: Record<string, unknown>) => typeof a.lat === "number" && typeof a.lon === "number")
      .map((a: Record<string, unknown>) => ({
        item_id: `adsb_${String(a.hex || "")}`,
        lat: Number(a.lat),
        lon: Number(a.lon),
        label: String(a.flight || a.hex || "AC").trim(),
        severity: 0.25,
        timestamp_utc: fetchedAt,
        meta: {
          alt_baro: typeof a.alt_baro === "number" ? a.alt_baro : null,
          gs_kt: typeof a.gs === "number" ? a.gs : null,
        },
      }));
    return {
      layer_id: "adsb",
      label: "ADS-B Aircraft (Hormuz Sector)",
      status: "OK",
      fetched_at_utc: fetchedAt,
      age_s: 0,
      cadence_hint: "Minutes",
      item_count: items.length,
      source_url: "https://api.adsb.lol",
      note: "Open community ADS-B feed",
      items,
    };
  } catch {
    return {
      layer_id: "adsb",
      label: "ADS-B Aircraft (Hormuz Sector)",
      status: "DEGRADED",
      fetched_at_utc: fetchedAt,
      age_s: 0,
      cadence_hint: "Minutes",
      item_count: 0,
      source_url: "https://api.adsb.lol",
      note: "Upstream unavailable",
      items: [],
    };
  }
}

async function fetchAsam(): Promise<LiveLayerSnapshot> {
  const fetchedAt = new Date().toISOString();
  const url =
    "https://services.arcgis.com/LBbVDC0hKPAnLRpO/arcgis/rest/services/ASAM_events/FeatureServer/0/query?where=1%3D1&resultRecordCount=40&orderByFields=dateofocc%20DESC&f=json";
  try {
    const safe = assertSafeExternalUrl(url);
    const res = await fetch(safe.toString(), { signal: AbortSignal.timeout(6000) });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const feats = Array.isArray(data?.features) && !data?.error ? data.features : [];
    const items: LayerItem[] = [];
    for (const f of feats) {
      const g = f?.geometry;
      const a = f?.attributes || {};
      if (typeof g?.y !== "number" || typeof g?.x !== "number") continue;
      items.push({
        item_id: `asam_${String(a.reference || a.OBJECTID || items.length)}`,
        lat: g.y,
        lon: g.x,
        label: String(a.subreg || a.hostility || "Maritime Incident"),
        severity: 0.75,
        timestamp_utc:
          typeof a.dateofocc === "number" ? new Date(a.dateofocc).toISOString() : fetchedAt,
        meta: { victim: a.victim ? String(a.victim) : null, aggressor: a.aggressor ? String(a.aggressor) : null },
      });
    }
    return {
      layer_id: "asam",
      label: "NGA ASAM Maritime Alerts (Esri Mirror)",
      status: items.length > 0 ? "OK" : "DEGRADED",
      fetched_at_utc: fetchedAt,
      age_s: 0,
      cadence_hint: "Hours–days",
      item_count: items.length,
      source_url: "https://services.arcgis.com/LBbVDC0hKPAnLRpO",
      note: "msi.nga.mil excluded by policy; Esri mirror used",
      items,
    };
  } catch {
    return {
      layer_id: "asam",
      label: "NGA ASAM Maritime Alerts (Esri Mirror)",
      status: "DEGRADED",
      fetched_at_utc: fetchedAt,
      age_s: 0,
      cadence_hint: "Hours–days",
      item_count: 0,
      source_url: "https://services.arcgis.com/LBbVDC0hKPAnLRpO",
      note: "Upstream unavailable",
      items: [],
    };
  }
}

async function fetchFirms(): Promise<LiveLayerSnapshot> {
  const fetchedAt = new Date().toISOString();
  const key = process.env.FIRMS_MAP_KEY?.trim();
  if (!key) {
    return {
      layer_id: "firms",
      label: "NASA FIRMS VIIRS Thermal Hotspots",
      status: "AUTH_REQUIRED",
      fetched_at_utc: fetchedAt,
      age_s: 0,
      cadence_hint: "Sub-daily (375m VIIRS)",
      item_count: 0,
      source_url: "https://firms.modaps.eosdis.nasa.gov",
      note: "Set server-only FIRMS_MAP_KEY on Vercel to enable live thermal polling.",
      items: [],
    };
  }
  const sources = ["VIIRS_NOAA20_NRT", "VIIRS_NOAA21_NRT"] as const;
  try {
    let lines: string[] = [];
    let usedSource: string = sources[0];
    for (const src of sources) {
      const url = `https://firms.modaps.eosdis.nasa.gov/api/area/csv/${encodeURIComponent(key)}/${src}/48,23,58,31/1`;
      const safe = assertSafeExternalUrl(url);
      const res = await fetch(safe.toString(), { signal: AbortSignal.timeout(7000) });
      if (!res.ok) continue;
      const csv = await res.text();
      const candidateLines = csv.split(/\r?\n/).filter(Boolean);
      if (candidateLines.length >= 2) {
        lines = candidateLines;
        usedSource = src;
        break;
      }
    }
    if (lines.length < 2) {
      return {
        layer_id: "firms",
        label: "NASA FIRMS VIIRS Thermal Hotspots",
        status: "OK",
        fetched_at_utc: fetchedAt,
        age_s: 0,
        cadence_hint: "Sub-daily (375m VIIRS)",
        item_count: 0,
        source_url: "https://firms.modaps.eosdis.nasa.gov",
        note: "0 active detections in Persian Gulf sector (NOAA-20/21)",
        items: [],
      };
    }
    const headers = lines[0].split(",");
    const latIdx = headers.indexOf("latitude");
    const lonIdx = headers.indexOf("longitude");
    const frpIdx = headers.indexOf("frp");
    const acqIdx = headers.indexOf("acq_date");
    const items: LayerItem[] = [];
    for (let i = 1; i < Math.min(lines.length, 150); i++) {
      const cols = lines[i].split(",");
      const lat = Number(cols[latIdx]);
      const lon = Number(cols[lonIdx]);
      const frp = frpIdx >= 0 ? Number(cols[frpIdx]) : 0;
      if (Number.isNaN(lat) || Number.isNaN(lon)) continue;
      items.push({
        item_id: `firms_${i}`,
        lat,
        lon,
        label: `VIIRS FRP ${frp.toFixed(1)} MW`,
        severity: Math.min(1, frp / 50),
        timestamp_utc: acqIdx >= 0 && cols[acqIdx] ? `${cols[acqIdx]}T00:00:00Z` : fetchedAt,
        meta: { frp_mw: frp, source: usedSource },
      });
    }
    return {
      layer_id: "firms",
      label: "NASA FIRMS VIIRS Thermal Hotspots",
      status: "OK",
      fetched_at_utc: fetchedAt,
      age_s: 0,
      cadence_hint: "Sub-daily (375m VIIRS)",
      item_count: items.length,
      source_url: "https://firms.modaps.eosdis.nasa.gov",
      note: `Server-keyed Persian Gulf ${usedSource}`,
      items,
    };
  } catch {
    return {
      layer_id: "firms",
      label: "NASA FIRMS VIIRS Thermal Hotspots",
      status: "DEGRADED",
      fetched_at_utc: fetchedAt,
      age_s: 0,
      cadence_hint: "Sub-daily (375m VIIRS)",
      item_count: 0,
      source_url: "https://firms.modaps.eosdis.nasa.gov",
      note: "Upstream error (API key never exposed)",
      items: [],
    };
  }
}

export async function GET(req: NextRequest) {
  try {
    rejectArbitraryUrlQueryParam(req.nextUrl.searchParams);
  } catch (err) {
    return NextResponse.json(
      { error: (err as Error).message, status: "BLOCKED_SSRF" },
      { status: 400 },
    );
  }

  const [portwatch, adsb, asam, firms] = await Promise.all([
    fetchPortWatch(),
    fetchAdsbHormuz(),
    fetchAsam(),
    fetchFirms(),
  ]);

  const layers: Record<string, LiveLayerSnapshot> = {
    portwatch,
    adsb,
    asam,
    firms,
  };

  // Merge snapshot fallback for any layer that failed/degraded if available
  try {
    const snapPath = path.join(process.cwd(), "public", "data_snapshot", "live_layers.json");
    const snap = JSON.parse(await fs.readFile(snapPath, "utf8")) as {
      layers?: Record<string, LiveLayerSnapshot>;
    };
    if (snap?.layers) {
      for (const [k, v] of Object.entries(snap.layers)) {
        if (!layers[k] || (layers[k].status === "DEGRADED" && v.item_count > 0)) {
          layers[k] = { ...v, note: `${v.note} (snapshot fallback)` };
        }
      }
    }
  } catch {
    // No snapshot fallback available
  }

  return NextResponse.json(
    {
      schema_version: "neton-v7-layers-1.0.0",
      generated_at_utc: new Date().toISOString(),
      layers,
    },
    {
      headers: {
        "Cache-Control": "public, s-maxage=300, stale-while-revalidate=900",
      },
    },
  );
}
