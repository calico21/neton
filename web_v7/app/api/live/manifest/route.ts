import { NextRequest, NextResponse } from "next/server";
import fs from "node:fs/promises";
import path from "node:path";
import {
  assertSafeDataBaseUrl,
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

  const baseEnv = process.env.NEXT_PUBLIC_DATA_BASE_URL?.trim() || "";
  if (baseEnv && !baseEnv.startsWith("/")) {
    try {
      const safeBase = assertSafeDataBaseUrl(baseEnv);
      if (safeBase) {
        const target = `${safeBase.origin}${safeBase.pathname.replace(/\/+$/, "")}/manifest.json`;
        const upstream = await fetch(target, {
          headers: { "User-Agent": "Neton-v7-Vercel-Proxy/1.0" },
          next: { revalidate: 60 },
        });
        if (upstream.ok) {
          const data = await upstream.json();
          return NextResponse.json(data, {
            headers: {
              "Cache-Control": "public, s-maxage=60, stale-while-revalidate=300",
            },
          });
        }
      }
    } catch {
      // Fall through cleanly to local snapshot or DEGRADED response
    }
  }

  try {
    const localPath = path.join(process.cwd(), "public", "data_snapshot", "manifest.json");
    const raw = await fs.readFile(localPath, "utf8");
    return NextResponse.json(JSON.parse(raw), {
      headers: {
        "Cache-Control": "public, s-maxage=60, stale-while-revalidate=300",
        "X-Neton-Source": "local_snapshot_fallback",
      },
    });
  } catch {
    return NextResponse.json(
      {
        status: "DEGRADED",
        error: "No manifest available from CDN or local snapshot.",
      },
      { status: 503 },
    );
  }
}
