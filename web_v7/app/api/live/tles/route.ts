import { NextRequest, NextResponse } from "next/server";
import fs from "node:fs/promises";
import path from "node:path";
import crypto from "node:crypto";
import {
  assertSafeExternalUrl,
  rejectArbitraryUrlQueryParam,
} from "@/lib/ssrf_guard";

export const runtime = "nodejs";

const TARGET_SPECS: Array<{
  match: RegExp;
  constellation: string;
  sensor_class: "SAR_C" | "OPTICAL_MSI" | "THERMAL_TIRS" | "ATMOS_TROPOMI" | "VIIRS_THERMAL";
  nominal_resolution_m: number;
  swath_km: number;
}> = [
  { match: /^SENTINEL-1[A-D]\b/i, constellation: "Copernicus Sentinel-1", sensor_class: "SAR_C", nominal_resolution_m: 10, swath_km: 250 },
  { match: /^SENTINEL-2[A-C]\b/i, constellation: "Copernicus Sentinel-2", sensor_class: "OPTICAL_MSI", nominal_resolution_m: 10, swath_km: 290 },
  { match: /^SENTINEL-3[A-B]\b/i, constellation: "Copernicus Sentinel-3", sensor_class: "OPTICAL_MSI", nominal_resolution_m: 300, swath_km: 1270 },
  { match: /^SENTINEL-5P\b/i, constellation: "Copernicus Sentinel-5P", sensor_class: "ATMOS_TROPOMI", nominal_resolution_m: 3500, swath_km: 2600 },
  { match: /^SENTINEL-6A\b/i, constellation: "Copernicus Sentinel-6", sensor_class: "SAR_C", nominal_resolution_m: 300, swath_km: 150 },
  { match: /^LANDSAT [89]\b/i, constellation: "USGS/NASA Landsat", sensor_class: "THERMAL_TIRS", nominal_resolution_m: 30, swath_km: 185 },
  { match: /^(SUOMI NPP|NOAA[- ]20|NOAA[- ]21)\b/i, constellation: "JPSS VIIRS", sensor_class: "VIIRS_THERMAL", nominal_resolution_m: 375, swath_km: 3040 },
  { match: /^TERRA$/i, constellation: "NASA EOS", sensor_class: "THERMAL_TIRS", nominal_resolution_m: 250, swath_km: 2330 },
  { match: /^AQUA$/i, constellation: "NASA EOS", sensor_class: "THERMAL_TIRS", nominal_resolution_m: 250, swath_km: 2330 },
  { match: /^CRYOSAT[- ]?2\b/i, constellation: "ESA Earth Explorer", sensor_class: "SAR_C", nominal_resolution_m: 250, swath_km: 150 },
  { match: /^SWOT\b/i, constellation: "NASA/CNES SWOT", sensor_class: "SAR_C", nominal_resolution_m: 100, swath_km: 120 },
  { match: /^METOP[- ]?[BC]\b/i, constellation: "EUMETSAT MetOp", sensor_class: "ATMOS_TROPOMI", nominal_resolution_m: 1000, swath_km: 2900 },
  { match: /^TERRASAR[- ]?X\b/i, constellation: "DLR TerraSAR-X", sensor_class: "SAR_C", nominal_resolution_m: 3, swath_km: 30 },
];

function parseEpochUtc(line1: string): string {
  const yy = Number(line1.slice(18, 20));
  const doy = Number(line1.slice(20, 32));
  if (Number.isNaN(yy) || Number.isNaN(doy)) return new Date().toISOString();
  const year = yy < 57 ? 2000 + yy : 1900 + yy;
  const ms = Date.UTC(year, 0, 1) + (doy - 1) * 86400_000;
  return new Date(ms).toISOString();
}

function parse3le(text: string, sourceUrl: string) {
  const lines = text
    .split(/\r?\n/)
    .map((l) => l.trimEnd())
    .filter((l) => l.trim().length > 0);
  const nowMs = Date.now();
  const out = [];
  for (let i = 0; i + 2 < lines.length; ) {
    const name = lines[i].trim();
    const l1 = lines[i + 1].trim();
    const l2 = lines[i + 2].trim();
    if (!l1.startsWith("1 ") || !l2.startsWith("2 ")) {
      i += 1;
      continue;
    }
    i += 3;
    const spec = TARGET_SPECS.find((s) => s.match.test(name));
    if (!spec) continue;
    const noradId = Number(l1.slice(2, 7).trim());
    const epochIso = parseEpochUtc(l1);
    const ageHours = Math.max(0, (nowMs - new Date(epochIso).getTime()) / 3600_000);
    const sha = crypto.createHash("sha256").update(`${name}\n${l1}\n${l2}`).digest("hex");
    out.push({
      norad_id: noradId,
      name,
      constellation: spec.constellation,
      sensor_class: spec.sensor_class,
      nominal_resolution_m: spec.nominal_resolution_m,
      swath_km: spec.swath_km,
      line1: l1,
      line2: l2,
      tle_epoch_utc: epochIso,
      tle_age_hours: Number(ageHours.toFixed(2)),
      is_stale: ageHours > 48,
      source_url: sourceUrl,
      sha256: sha,
      ground_track_preview: [],
      pass_direction_now: "NADIR",
    });
  }
  return out;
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

  const urls = [
    "https://celestrak.org/NORAD/elements/gp.php?GROUP=resource&FORMAT=tle",
    "https://celestrak.org/NORAD/elements/gp.php?GROUP=weather&FORMAT=tle",
    "https://celestrak.org/NORAD/elements/gp.php?GROUP=science&FORMAT=tle",
    "https://celestrak.org/NORAD/elements/gp.php?CATNR=62261&FORMAT=tle",
    "https://celestrak.org/NORAD/elements/gp.php?CATNR=25994&FORMAT=tle",
  ];
  const byId = new Map<number, ReturnType<typeof parse3le>[number]>();
  const warnings: string[] = [];

  for (const rawUrl of urls) {
    try {
      const safe = assertSafeExternalUrl(rawUrl);
      const res = await fetch(safe.toString(), {
        headers: { "User-Agent": "Neton-v7-Vercel-Proxy/1.0" },
        signal: AbortSignal.timeout(7000),
        next: { revalidate: 21600 },
      });
      if (!res.ok) {
        warnings.push(`CelesTrak HTTP ${res.status} for ${safe.search}`);
        continue;
      }
      const txt = await res.text();
      for (const rec of parse3le(txt, safe.toString())) {
        byId.set(rec.norad_id, rec);
      }
    } catch {
      warnings.push(`CelesTrak fetch failed for ${rawUrl}`);
    }
  }

  if (byId.size > 0) {
    const nowIso = new Date().toISOString();
    return NextResponse.json(
      {
        schema_version: "neton-v7-tles-1.0.0",
        fetched_at_utc: nowIso,
        ingested_at_utc: nowIso,
        status: warnings.length === 0 ? "OK" : "DEGRADED",
        source: "celestrak_live_proxy",
        satellites: Array.from(byId.values()).sort((a, b) => a.name.localeCompare(b.name)),
        warnings,
      },
      {
        headers: {
          "Cache-Control": "public, s-maxage=21600, stale-while-revalidate=43200",
        },
      },
    );
  }

  // Graceful fallback to cached snapshot
  try {
    const localPath = path.join(process.cwd(), "public", "data_snapshot", "tles.json");
    const raw = await fs.readFile(localPath, "utf8");
    const parsed = JSON.parse(raw);
    parsed.status = "DEGRADED";
    parsed.warnings = [...(parsed.warnings || []), "Serving cached snapshot after CelesTrak error."];
    return NextResponse.json(parsed, {
      headers: {
        "Cache-Control": "public, s-maxage=300, stale-while-revalidate=3600",
      },
    });
  } catch {
    return NextResponse.json(
      { status: "DEGRADED", satellites: [], warnings: [...warnings, "No cached TLE snapshot."] },
      { status: 503 },
    );
  }
}
