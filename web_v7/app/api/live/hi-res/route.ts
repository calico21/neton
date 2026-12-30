import { NextRequest, NextResponse } from "next/server";
import {
  assertSafeExternalUrl,
  rejectArbitraryUrlQueryParam,
} from "@/lib/ssrf_guard";

export const runtime = "nodejs";

const ALLOWED_COLLECTIONS = new Set(["sentinel-2-l2a", "sentinel-1-rtc"]);
const SAFE_ITEM_ID = /^[A-Za-z0-9_.-]{4,160}$/;
const SAFE_DATE = /^\d{4}-\d{2}-\d{2}$/;
const SAFE_ISO_UTC = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$/;

interface StacFeature {
  id: string;
  bbox?: [number, number, number, number];
  properties?: {
    datetime?: string;
    "eo:cloud_cover"?: number;
  };
}

async function handleSearch(params: URLSearchParams) {
  const bboxRaw = params.get("bbox") || "";
  const mode = (params.get("mode") || "rgb").toLowerCase();

  const bboxParts = bboxRaw.split(",").map(Number);
  if (
    bboxParts.length !== 4 ||
    bboxParts.some((n) => !Number.isFinite(n)) ||
    bboxParts[2] <= bboxParts[0] ||
    bboxParts[3] <= bboxParts[1] ||
    bboxParts[0] < -180 ||
    bboxParts[2] > 180 ||
    bboxParts[1] < -85 ||
    bboxParts[3] > 85
  ) {
    return NextResponse.json({ error: "Invalid bbox parameter" }, { status: 400 });
  }

  if (!["rgb", "swir", "sar"].includes(mode)) {
    return NextResponse.json({ error: "Invalid mode (rgb|swir|sar)" }, { status: 400 });
  }

  const tvRaw = (params.get("tv") || "").trim();
  let tvMaxMs: number;
  if (SAFE_ISO_UTC.test(tvRaw)) {
    tvMaxMs = Date.parse(tvRaw);
  } else if (SAFE_DATE.test(tvRaw)) {
    tvMaxMs = Date.parse(`${tvRaw}T23:59:59.999Z`);
  } else {
    tvMaxMs = Date.now();
  }
  if (!Number.isFinite(tvMaxMs)) {
    tvMaxMs = Date.now();
  }
  const tvMaxIso = new Date(tvMaxMs).toISOString();
  const startIso = new Date(tvMaxMs - 45 * 86_400_000).toISOString();
  const collection = mode === "sar" ? "sentinel-1-rtc" : "sentinel-2-l2a";

  const stacUrl = new URL("https://planetarycomputer.microsoft.com/api/stac/v1/search");
  stacUrl.searchParams.set("collections", collection);
  stacUrl.searchParams.set("bbox", bboxParts.map((n) => n.toFixed(4)).join(","));
  stacUrl.searchParams.set("datetime", `${startIso}/${tvMaxIso}`);
  stacUrl.searchParams.set("limit", "15");
  stacUrl.searchParams.set("sortby", "-datetime");

  const safe = assertSafeExternalUrl(stacUrl.toString());
  const upstream = await fetch(safe.toString(), {
    headers: { "User-Agent": "Neton-v7-HiRes-Proxy/1.0" },
    signal: AbortSignal.timeout(8000),
    next: { revalidate: 3600 },
  });
  if (!upstream.ok) {
    return NextResponse.json(
      { error: `STAC search HTTP ${upstream.status}` },
      { status: 502 },
    );
  }

  const data = (await upstream.json()) as { features?: StacFeature[] };
  const rawFeatures = Array.isArray(data?.features) ? data.features : [];
  // Strict server-side no-lookahead guard: drop any item acquired after T_v.
  const features = rawFeatures.filter((f) => {
    const dt = f.properties?.datetime;
    if (!dt) return false;
    const ms = Date.parse(dt);
    return Number.isFinite(ms) && ms <= tvMaxMs;
  });
  if (features.length === 0) {
    return NextResponse.json({ item: null, collection, note: "No recent items in bbox" }, {
      headers: { "Cache-Control": "public, s-maxage=1800, stale-while-revalidate=3600" },
    });
  }

  // Prefer newest very clear scene (<15% cloud) for optical; else clearest (<25%),
  // else lowest-cloud scene in window so cloudy patches never mask Esri silently.
  let chosen = features[0];
  if (collection === "sentinel-2-l2a") {
    const clear15 = features.find((f) => {
      const cc = f.properties?.["eo:cloud_cover"];
      return typeof cc === "number" && cc < 15;
    });
    if (clear15) {
      chosen = clear15;
    } else {
      const withCloud = features.filter(
        (f) => typeof f.properties?.["eo:cloud_cover"] === "number",
      );
      if (withCloud.length > 0) {
        withCloud.sort((a, b) => {
          const ca = a.properties?.["eo:cloud_cover"] ?? 100;
          const cb = b.properties?.["eo:cloud_cover"] ?? 100;
          return ca - cb;
        });
        chosen = withCloud[0];
      }
    }
  }

  const cloudCoverPct =
    typeof chosen.properties?.["eo:cloud_cover"] === "number"
      ? Number(chosen.properties["eo:cloud_cover"].toFixed(1))
      : null;
  const highCloud = collection === "sentinel-2-l2a" && cloudCoverPct !== null && cloudCoverPct > 25;

  const itemId = String(chosen.id || "");
  if (!SAFE_ITEM_ID.test(itemId)) {
    return NextResponse.json({ error: "Upstream returned invalid item ID" }, { status: 502 });
  }

  const tileUrl = `/api/live/hi-res?action=tile&collection=${encodeURIComponent(collection)}&item=${encodeURIComponent(itemId)}&mode=${encodeURIComponent(mode)}&z={z}&x={x}&y={y}`;

  return NextResponse.json(
    {
      collection,
      itemId,
      bbox: Array.isArray(chosen.bbox) && chosen.bbox.length === 4 ? chosen.bbox : null,
      acquiredAtUtc: chosen.properties?.datetime ?? null,
      cloudCoverPct,
      highCloud,
      mode,
      tileUrl,
    },
    {
      headers: {
        "Cache-Control": "public, s-maxage=3600, stale-while-revalidate=86400",
        "X-Neton-Source": "mpc-stac",
      },
    },
  );
}

async function handleTile(params: URLSearchParams) {
  const collection = params.get("collection") || "";
  const item = params.get("item") || "";
  const mode = (params.get("mode") || "rgb").toLowerCase();
  const z = Number(params.get("z"));
  const x = Number(params.get("x"));
  const y = Number(params.get("y"));

  if (!ALLOWED_COLLECTIONS.has(collection)) {
    return NextResponse.json({ error: "Disallowed collection" }, { status: 400 });
  }
  if (!SAFE_ITEM_ID.test(item)) {
    return NextResponse.json({ error: "Invalid item identifier" }, { status: 400 });
  }
  if (!["rgb", "swir", "sar"].includes(mode)) {
    return NextResponse.json({ error: "Invalid mode" }, { status: 400 });
  }
  if (
    !Number.isInteger(z) ||
    z < 8 ||
    z > 14 ||
    !Number.isInteger(x) ||
    !Number.isInteger(y) ||
    x < 0 ||
    y < 0 ||
    x >= 2 ** z ||
    y >= 2 ** z
  ) {
    return NextResponse.json({ error: "Tile coordinates out of allowed range (z=8..14)" }, { status: 400 });
  }

  let qs = "";
  if (collection === "sentinel-1-rtc") {
    qs = "assets=vv&rescale=0,0.4&colormap_name=gray";
  } else if (mode === "swir") {
    qs =
      "asset_as_band=True&expression=B12%3BB11%3BB08&rescale=0,4500&rescale=0,4500&rescale=0,4500&color_formula=Gamma+RGB+1.2+Saturation+0.90";
  } else {
    // Use calibrated raw L2A surface reflectance (B04/B03/B02) instead of pre-baked
    // `assets=visual` TCI, which clips bright desert sand and crushes dark vegetation.
    qs =
      "assets=B04&assets=B03&assets=B02&rescale=0,4500&rescale=0,4500&rescale=0,4500&color_formula=Gamma+RGB+1.2+Saturation+0.88";
  }

  const ext = collection === "sentinel-1-rtc" ? "" : ".png";
  const upstreamUrl = `https://planetarycomputer.microsoft.com/api/data/v1/collections/${collection}/items/${encodeURIComponent(item)}/tiles/WebMercatorQuad/${z}/${x}/${y}@1x${ext}?${qs}`;
  const safe = assertSafeExternalUrl(upstreamUrl);

  // Retry once automatically when MPC TiTiler returns 424 on cold item warm-up
  let res: Response | null = null;
  for (let attempt = 0; attempt < 2; attempt++) {
    res = await fetch(safe.toString(), {
      headers: { "User-Agent": "Neton-v7-HiRes-Proxy/1.0" },
      signal: AbortSignal.timeout(10000),
    });
    if (res.status !== 424) break;
  }

  if (!res || !res.ok) {
    const status = res?.status === 404 || res?.status === 500 || res?.status === 424 ? 404 : 502;
    return NextResponse.json(
      { error: `TiTiler upstream HTTP ${res?.status ?? 502}` },
      { status },
    );
  }

  const bytes = await res.arrayBuffer();
  const contentType = res.headers.get("content-type") || "image/png";
  return new NextResponse(bytes, {
    status: 200,
    headers: {
      "Content-Type": contentType,
      "Cache-Control": "public, s-maxage=3600, stale-while-revalidate=86400",
      "X-Neton-Source": "mpc-titiler",
    },
  });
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

  const action = req.nextUrl.searchParams.get("action") || "search";
  try {
    if (action === "tile") return await handleTile(req.nextUrl.searchParams);
    if (action === "search") return await handleSearch(req.nextUrl.searchParams);
    return NextResponse.json({ error: "Unknown action (search|tile)" }, { status: 400 });
  } catch {
    return NextResponse.json({ error: "Hi-res proxy upstream error" }, { status: 502 });
  }
}
