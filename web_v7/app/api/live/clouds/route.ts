import { NextRequest, NextResponse } from "next/server";
import fs from "node:fs/promises";
import path from "node:path";
import {
  assertSafeExternalUrl,
  rejectArbitraryUrlQueryParam,
} from "@/lib/ssrf_guard";
import type { RoisPayload } from "@/lib/types";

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

  let rois: RoisPayload["rois"] = [];
  try {
    const localRois = path.join(process.cwd(), "public", "data_snapshot", "rois.json");
    const payload = JSON.parse(await fs.readFile(localRois, "utf8")) as RoisPayload;
    rois = payload.rois || [];
  } catch {
    return NextResponse.json({ status: "DEGRADED", clouds_by_roi: {}, error: "ROI registry unavailable" }, { status: 503 });
  }

  // Strictly only allowlisted coordinates from our curated ROI registry
  const requestedId = req.nextUrl.searchParams.get("roi_id");
  const subset = requestedId ? rois.filter((r) => r.roi_id === requestedId) : rois;
  if (requestedId && subset.length === 0) {
    return NextResponse.json({ error: "Unknown roi_id" }, { status: 404 });
  }

  const cloudsByRoi: Record<string, { cloud_pct: number | null; modality: string }> = {};
  const chunkSize = 20;
  let status: "OK" | "DEGRADED" = "OK";

  for (let i = 0; i < subset.length; i += chunkSize) {
    const chunk = subset.slice(i, i + chunkSize);
    const lats = chunk.map((r) => r.lat.toFixed(3)).join(",");
    const lons = chunk.map((r) => r.lon.toFixed(3)).join(",");
    const rawUrl = `https://api.open-meteo.com/v1/forecast?latitude=${lats}&longitude=${lons}&current=cloud_cover&timezone=UTC`;
    try {
      const safe = assertSafeExternalUrl(rawUrl);
      const res = await fetch(safe.toString(), {
        headers: { "User-Agent": "Neton-v7-Vercel-Proxy/1.0" },
        signal: AbortSignal.timeout(6000),
        next: { revalidate: 1800 },
      });
      if (!res.ok) {
        status = "DEGRADED";
        continue;
      }
      const data = await res.json();
      const arr = Array.isArray(data) ? data : [data];
      chunk.forEach((roi, idx) => {
        const pct = arr[idx]?.current?.cloud_cover;
        const val = typeof pct === "number" ? pct : null;
        cloudsByRoi[roi.roi_id] = {
          cloud_pct: val,
          modality: val === null ? "UNKNOWN" : val > 40 ? "FORCE_SAR_S5P" : "OPTICAL_OK",
        };
      });
    } catch {
      status = "DEGRADED";
    }
  }

  return NextResponse.json(
    {
      fetched_at_utc: new Date().toISOString(),
      status,
      clouds_by_roi: cloudsByRoi,
    },
    {
      headers: {
        "Cache-Control": "public, s-maxage=1800, stale-while-revalidate=3600",
      },
    },
  );
}
