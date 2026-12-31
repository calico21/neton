import { NextRequest, NextResponse } from "next/server";
import fs from "node:fs/promises";
import path from "node:path";
import {
  assertSafeExternalUrl,
  rejectArbitraryUrlQueryParam,
} from "@/lib/ssrf_guard";

export const runtime = "nodejs";

export async function GET(req: NextRequest) {
  try {
    rejectArbitraryUrlQueryParam(req.nextUrl.searchParams);
  } catch (err) {
    return NextResponse.json(
      { error: (err as Error).message, status: "BLOCKED_SSRF" },
      { status: 400 },
    );
  }

  // Prefer verified local snapshot first for instant load & zero external churn
  try {
    const snapPath = path.join(process.cwd(), "public", "subsea_cables.json");
    const raw = await fs.readFile(snapPath, "utf8");
    return new NextResponse(raw, {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "public, s-maxage=86400, stale-while-revalidate=604800",
        "X-Neton-Source": "telegeography-snapshot",
      },
    });
  } catch {
    // Fallback to live TeleGeography API v3
  }

  try {
    const safe = assertSafeExternalUrl("https://www.submarinecablemap.com/api/v3/cable/cable-geo.json");
    const res = await fetch(safe.toString(), {
      headers: { "User-Agent": "Neton-v7-Orbital/1.0" },
      signal: AbortSignal.timeout(9000),
      next: { revalidate: 86400 },
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const features = Array.isArray(data?.features) ? data.features : [];
    return NextResponse.json(
      {
        schema_version: "neton-v7-subsea-1.0.0",
        source: "TeleGeography Submarine Cable Map (https://www.submarinecablemap.com)",
        fetched_at_utc: new Date().toISOString(),
        count: features.length,
        type: "FeatureCollection",
        features,
      },
      {
        headers: {
          "Cache-Control": "public, s-maxage=86400, stale-while-revalidate=604800",
        },
      },
    );
  } catch {
    return NextResponse.json(
      { schema_version: "neton-v7-subsea-1.0.0", count: 0, type: "FeatureCollection", features: [] },
      { status: 200 },
    );
  }
}
