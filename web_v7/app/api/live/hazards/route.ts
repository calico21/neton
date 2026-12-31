import { NextRequest, NextResponse } from "next/server";
import fs from "node:fs/promises";
import path from "node:path";
import {
  assertSafeExternalUrl,
  rejectArbitraryUrlQueryParam,
} from "@/lib/ssrf_guard";

export const runtime = "nodejs";

export interface RawHazardEvent {
  event_id: string;
  source: "usgs" | "eonet";
  kind: string;
  title: string;
  lat: number;
  lon: number;
  time_utc: string;
  magnitude: number | null;
  depth_km: number | null;
  url: string | null;
}

async function fetchUsgs(): Promise<{ events: RawHazardEvent[]; ok: boolean }> {
  const url =
    "https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson&minmagnitude=4.0&limit=120&orderby=time";
  try {
    const safe = assertSafeExternalUrl(url);
    const res = await fetch(safe.toString(), {
      headers: { "User-Agent": "Neton-v7-Orbital/1.0" },
      signal: AbortSignal.timeout(7000),
      next: { revalidate: 300 },
    });
    if (!res.ok) return { events: [], ok: false };
    const data = await res.json();
    const feats = Array.isArray(data?.features) ? data.features : [];
    const events: RawHazardEvent[] = [];
    for (const f of feats) {
      const coords = f?.geometry?.coordinates;
      const p = f?.properties || {};
      if (!Array.isArray(coords) || coords.length < 2) continue;
      const lon = Number(coords[0]);
      const lat = Number(coords[1]);
      const depth = coords.length >= 3 && Number.isFinite(Number(coords[2])) ? Number(coords[2]) : null;
      if (!Number.isFinite(lat) || !Number.isFinite(lon)) continue;
      const timeMs = typeof p.time === "number" ? p.time : Date.now();
      events.push({
        event_id: `usgs_${String(f.id ?? events.length)}`,
        source: "usgs",
        kind: "earthquake",
        title: String(p.title || `M${p.mag ?? "?"} Earthquake`),
        lat: Number(lat.toFixed(4)),
        lon: Number(lon.toFixed(4)),
        time_utc: new Date(timeMs).toISOString(),
        magnitude: typeof p.mag === "number" ? Number(p.mag.toFixed(2)) : null,
        depth_km: depth !== null ? Number(depth.toFixed(1)) : null,
        url: typeof p.url === "string" ? p.url : null,
      });
    }
    return { events, ok: true };
  } catch {
    return { events: [], ok: false };
  }
}

async function fetchEonet(): Promise<{ events: RawHazardEvent[]; ok: boolean }> {
  const url = "https://eonet.gsfc.nasa.gov/api/v3/events?status=open&limit=60";
  try {
    const safe = assertSafeExternalUrl(url);
    const res = await fetch(safe.toString(), {
      headers: { "User-Agent": "Neton-v7-Orbital/1.0" },
      signal: AbortSignal.timeout(7000),
      next: { revalidate: 600 },
    });
    if (!res.ok) return { events: [], ok: false };
    const data = await res.json();
    const rawEvents = Array.isArray(data?.events) ? data.events : [];
    const events: RawHazardEvent[] = [];
    for (const ev of rawEvents) {
      const geoms = Array.isArray(ev?.geometry) ? ev.geometry : [];
      const last = geoms[geoms.length - 1];
      if (!last || last.type !== "Point" || !Array.isArray(last.coordinates)) continue;
      const lon = Number(last.coordinates[0]);
      const lat = Number(last.coordinates[1]);
      if (!Number.isFinite(lat) || !Number.isFinite(lon)) continue;
      const cat = Array.isArray(ev?.categories) && ev.categories[0]?.id ? String(ev.categories[0].id) : "hazard";
      const timeUtc = typeof last.date === "string" ? last.date : new Date().toISOString();
      const srcUrl = Array.isArray(ev?.sources) && typeof ev.sources[0]?.url === "string" ? ev.sources[0].url : null;
      events.push({
        event_id: `eonet_${String(ev.id ?? events.length)}`,
        source: "eonet",
        kind: cat,
        title: String(ev.title || "Natural Event"),
        lat: Number(lat.toFixed(4)),
        lon: Number(lon.toFixed(4)),
        time_utc: new Date(timeUtc).toISOString(),
        magnitude: typeof last.magnitudeValue === "number" ? last.magnitudeValue : null,
        depth_km: null,
        url: srcUrl,
      });
    }
    return { events, ok: true };
  } catch {
    return { events: [], ok: false };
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

  const tvParam = req.nextUrl.searchParams.get("tv")?.trim() || null;
  let tvMs = Number.POSITIVE_INFINITY;
  if (tvParam) {
    const parsed = Date.parse(tvParam);
    if (Number.isFinite(parsed)) tvMs = parsed;
  }

  const [usgs, eonet] = await Promise.all([fetchUsgs(), fetchEonet()]);
  let events = [...usgs.events, ...eonet.events];
  let status: "OK" | "DEGRADED" = usgs.ok && eonet.ok ? "OK" : "DEGRADED";
  let source = "usgs_eonet_live";

  if (events.length === 0) {
    try {
      const snapPath = path.join(process.cwd(), "public", "hazards_snapshot.json");
      const raw = JSON.parse(await fs.readFile(snapPath, "utf8")) as { events?: RawHazardEvent[] };
      if (Array.isArray(raw?.events)) {
        events = raw.events;
        source = "hazards_snapshot_fallback";
        status = "DEGRADED";
      }
    } catch {
      // Keep empty list honestly
    }
  }

  // Strict bitemporal no-lookahead filter when tv cutoff is supplied
  const filtered = Number.isFinite(tvMs)
    ? events.filter((e) => {
        const ms = Date.parse(e.time_utc);
        return Number.isFinite(ms) && ms <= tvMs;
      })
    : events;

  filtered.sort((a, b) => Date.parse(b.time_utc) - Date.parse(a.time_utc));

  return NextResponse.json(
    {
      schema_version: "neton-v7-hazards-1.0.0",
      fetched_at_utc: new Date().toISOString(),
      tv_cutoff_utc: tvParam,
      status,
      source,
      usgs_status: usgs.ok ? "OK" : "DEGRADED",
      eonet_status: eonet.ok ? "OK" : "DEGRADED",
      count: filtered.length,
      events: filtered,
    },
    {
      headers: {
        "Cache-Control": "public, s-maxage=300, stale-while-revalidate=600",
      },
    },
  );
}
