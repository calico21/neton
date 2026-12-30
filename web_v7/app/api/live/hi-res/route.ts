import { NextRequest, NextResponse } from "next/server";
import {
  assertSafeExternalUrl,
  rejectArbitraryUrlQueryParam,
} from "@/lib/ssrf_guard";

export const runtime = "nodejs";

type MpcCollection = "sentinel-2-l2a" | "sentinel-1-rtc" | "landsat-c2-l2";
type MpcMode = "rgb" | "swir" | "ir" | "mndwi" | "ndvi" | "ndwi" | "thermal" | "sar";

const ALLOWED_COLLECTIONS = new Set<MpcCollection>([
  "sentinel-2-l2a",
  "sentinel-1-rtc",
  "landsat-c2-l2",
]);

const COLLECTION_MODES: Record<MpcCollection, Set<MpcMode>> = {
  "sentinel-2-l2a": new Set(["rgb", "swir", "ir", "mndwi", "ndvi", "ndwi"]),
  "sentinel-1-rtc": new Set(["sar"]),
  "landsat-c2-l2": new Set(["rgb", "swir", "ir", "thermal"]),
};

const ALL_MODES = new Set<MpcMode>([
  "rgb",
  "swir",
  "ir",
  "mndwi",
  "ndvi",
  "ndwi",
  "thermal",
  "sar",
]);

const SAFE_ITEM_ID = /^[A-Za-z0-9_.-]{4,160}$/;
const SAFE_SEARCH_ID = /^pc1\.\d{8,14}\.[a-f0-9]{16,64}$/;
const SAFE_DATE = /^\d{4}-\d{2}-\d{2}$/;
const SAFE_ISO_UTC = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$/;

const TILE_CACHE_HEADERS = {
  "Cache-Control": "public, s-maxage=3600, stale-while-revalidate=86400",
  "X-Neton-Source": "mpc-titiler",
};

// In-memory TTL caches so MPC's timestamped `pc1.<epoch>.<hex>` searchids are reused across
// equivalent queries and CDN `Cache-Control` actually hits instead of busting per request.
const MOSAIC_TTL_MS = 45 * 60_000;
const SEARCH_TTL_MS = 20 * 60_000;
const MAX_CACHE_ENTRIES = 200;

interface CacheEntry<T> {
  value: T;
  expiresAt: number;
}

const mosaicCache = new Map<string, CacheEntry<string>>();
const searchCache = new Map<string, CacheEntry<Record<string, unknown>>>();

function cacheGet<T>(map: Map<string, CacheEntry<T>>, key: string): T | null {
  const hit = map.get(key);
  if (!hit) return null;
  if (Date.now() > hit.expiresAt) {
    map.delete(key);
    return null;
  }
  return hit.value;
}

function cacheSet<T>(map: Map<string, CacheEntry<T>>, key: string, value: T, ttlMs: number) {
  if (map.size >= MAX_CACHE_ENTRIES) {
    const oldestKey = map.keys().next().value;
    if (oldestKey !== undefined) map.delete(oldestKey);
  }
  map.set(key, { value, expiresAt: Date.now() + ttlMs });
}

function roundToStep(val: number, step = 0.25): number {
  return Number((Math.round(val / step) * step).toFixed(2));
}

function normalizeBboxKey(bbox: [number, number, number, number], step = 0.25): [number, number, number, number] {
  return [
    Math.floor(bbox[0] / step) * step,
    Math.floor(bbox[1] / step) * step,
    Math.ceil(bbox[2] / step) * step,
    Math.ceil(bbox[3] / step) * step,
  ].map((v) => roundToStep(v, step)) as [number, number, number, number];
}

interface StacFeature {
  id: string;
  bbox?: [number, number, number, number];
  properties?: {
    datetime?: string;
    "eo:cloud_cover"?: number;
    "sar:polarizations"?: string[];
  };
  assets?: Record<string, unknown>;
}

function resolveCollection(mode: MpcMode, requestedRaw: string | null): MpcCollection | null {
  if (requestedRaw) {
    const req = requestedRaw.toLowerCase() as MpcCollection;
    if (!ALLOWED_COLLECTIONS.has(req)) return null;
    if (!COLLECTION_MODES[req].has(mode)) return null;
    return req;
  }
  if (mode === "sar") return "sentinel-1-rtc";
  if (mode === "thermal") return "landsat-c2-l2";
  return "sentinel-2-l2a";
}

function buildTitilerQuery(
  collection: MpcCollection,
  mode: MpcMode,
  singlePol = false,
): string {
  if (collection === "sentinel-1-rtc") {
    if (singlePol) {
      return "asset_as_band=True&expression=10*log10(where(vv>0,vv,0.0001))&rescale=-25,0&colormap_name=gray";
    }
    return "asset_as_band=True&expression=vv%3Bvh%3Bvv-vh&rescale=0,0.35&rescale=0,0.08&rescale=0,0.30";
  }

  if (collection === "landsat-c2-l2") {
    switch (mode) {
      case "thermal":
        // Verified MPC Landsat C2 L2 thermal asset key is `lwir11` (~38000=5.9C .. 47500=38.2C)
        return "assets=lwir11&rescale=38000,47500&colormap_name=magma";
      case "swir":
        return "asset_as_band=True&expression=swir22%3Bswir16%3Bnir08&rescale=7000,26000&rescale=7000,26000&rescale=7000,26000&color_formula=Gamma+RGB+1.2+Saturation+0.90";
      case "ir":
        return "asset_as_band=True&expression=nir08%3Bred%3Bgreen&rescale=7000,26000&rescale=7000,26000&rescale=7000,26000&color_formula=Gamma+RGB+1.2+Saturation+0.90";
      default:
        return "assets=red&assets=green&assets=blue&rescale=7000,26000&rescale=7000,26000&rescale=7000,26000&color_formula=Gamma+RGB+1.25+Saturation+0.88";
    }
  }

  // sentinel-2-l2a
  switch (mode) {
    case "swir":
      return "asset_as_band=True&expression=B12%3BB11%3BB08&rescale=0,4500&rescale=0,4500&rescale=0,4500&color_formula=Gamma+RGB+1.2+Saturation+0.90";
    case "ir":
      return "asset_as_band=True&expression=B08%3BB04%3BB03&rescale=0,4500&rescale=0,4500&rescale=0,4500&color_formula=Gamma+RGB+1.2+Saturation+0.90";
    case "mndwi":
      return "asset_as_band=True&expression=(B03-B11)/(B03%2BB11)&rescale=-0.6,0.6&colormap_name=rdbu";
    case "ndvi":
      return "asset_as_band=True&expression=(B08-B04)/(B08%2BB04)&rescale=-0.2,0.8&colormap_name=ylgn";
    case "ndwi":
      return "asset_as_band=True&expression=(B03-B08)/(B03%2BB08)&rescale=-0.6,0.6&colormap_name=blues";
    default:
      // Calibrated L2A surface reflectance instead of pre-baked `assets=visual` TCI
      return "assets=B04&assets=B03&assets=B02&rescale=0,4500&rescale=0,4500&rescale=0,4500&color_formula=Gamma+RGB+1.2+Saturation+0.88";
  }
}

function bboxFootprintKey(bbox?: [number, number, number, number]): string {
  if (!Array.isArray(bbox) || bbox.length !== 4) return "unknown";
  return bbox.map((v) => v.toFixed(1)).join(",");
}

function unionBboxes(features: StacFeature[]): [number, number, number, number] | null {
  let west = Infinity;
  let south = Infinity;
  let east = -Infinity;
  let north = -Infinity;
  for (const f of features) {
    if (!Array.isArray(f.bbox) || f.bbox.length !== 4) continue;
    west = Math.min(west, f.bbox[0]);
    south = Math.min(south, f.bbox[1]);
    east = Math.max(east, f.bbox[2]);
    north = Math.max(north, f.bbox[3]);
  }
  if (!Number.isFinite(west) || !Number.isFinite(east) || east <= west || north <= south) {
    return null;
  }
  return [west, south, east, north];
}

function hasDualPol(feature: StacFeature): boolean {
  const pols = feature.properties?.["sar:polarizations"];
  if (Array.isArray(pols)) {
    const upper = pols.map((p) => String(p).toUpperCase());
    return upper.includes("VV") && upper.includes("VH");
  }
  if (feature.assets && typeof feature.assets === "object") {
    return "vv" in feature.assets && "vh" in feature.assets;
  }
  return true;
}

async function tryRegisterMosaic(params: {
  collection: MpcCollection;
  bbox: [number, number, number, number];
  startIso: string;
  tvMaxIso: string;
  cloudMax: number | null;
}): Promise<{ searchid: string | null; cacheHit: boolean }> {
  const { collection, bbox, startIso, tvMaxIso, cloudMax } = params;
  const normBbox = normalizeBboxKey(bbox, 0.25);
  const startDay = startIso.slice(0, 10);
  const endHour = tvMaxIso.slice(0, 13);
  const cacheKey = `${collection}|${normBbox.join(",")}|${startDay}|${endHour}|c:${cloudMax ?? "any"}`;
  const cached = cacheGet(mosaicCache, cacheKey);
  if (cached) {
    return { searchid: cached, cacheHit: true };
  }

  const registerUrl = "https://planetarycomputer.microsoft.com/api/data/v1/mosaic/register";
  const safe = assertSafeExternalUrl(registerUrl);
  const body: Record<string, unknown> = {
    collections: [collection],
    bbox: normBbox,
    datetime: `${startIso}/${tvMaxIso}`,
    sortby: [{ field: "properties.datetime", direction: "desc" }],
  };
  if (cloudMax !== null && collection !== "sentinel-1-rtc") {
    body["filter-lang"] = "cql2-json";
    body.filter = {
      op: "lt",
      args: [{ property: "eo:cloud_cover" }, cloudMax],
    };
  }

  try {
    const res = await fetch(safe.toString(), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "User-Agent": "Neton-v7-HiRes-Proxy/1.0",
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(8000),
    });
    if (!res.ok) return { searchid: null, cacheHit: false };
    const json = (await res.json()) as { searchid?: string };
    const sid = typeof json?.searchid === "string" ? json.searchid : "";
    if (!SAFE_SEARCH_ID.test(sid)) return { searchid: null, cacheHit: false };
    cacheSet(mosaicCache, cacheKey, sid, MOSAIC_TTL_MS);
    return { searchid: sid, cacheHit: false };
  } catch {
    return { searchid: null, cacheHit: false };
  }
}

async function fetchUpstreamWithRetry(url: string): Promise<Response | null> {
  const safe = assertSafeExternalUrl(url);
  let res: Response | null = null;
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      res = await fetch(safe.toString(), {
        headers: { "User-Agent": "Neton-v7-HiRes-Proxy/1.0" },
        signal: AbortSignal.timeout(18000),
      });
      if (res.status !== 424 && res.status !== 503 && res.status !== 504) break;
    } catch (err) {
      if (attempt === 1) throw err;
    }
  }
  return res;
}

async function handleSearch(params: URLSearchParams) {
  const bboxRaw = params.get("bbox") || "";
  const modeRaw = (params.get("mode") || "rgb").toLowerCase() as MpcMode;
  const colRaw = params.get("collection");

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

  if (!ALL_MODES.has(modeRaw)) {
    return NextResponse.json(
      { error: "Invalid mode (rgb|swir|ir|mndwi|ndvi|ndwi|thermal|sar)" },
      { status: 400 },
    );
  }

  const collection = resolveCollection(modeRaw, colRaw);
  if (!collection) {
    return NextResponse.json(
      { error: `Mode '${modeRaw}' is not supported by requested collection` },
      { status: 400 },
    );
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

  const windowDays = collection === "landsat-c2-l2" ? 60 : 45;
  const tvMaxIso = new Date(tvMaxMs).toISOString();
  const startIso = new Date(tvMaxMs - windowDays * 86_400_000).toISOString();

  // Normalized search cache key (0.25 deg bbox + UTC hour for replay, 6h bucket for live)
  const normSearchBbox = normalizeBboxKey(bboxParts as [number, number, number, number], 0.25);
  const tvBucket = tvRaw ? tvMaxIso.slice(0, 13) : `${tvMaxIso.slice(0, 10)}T${String(Math.floor(new Date(tvMaxMs).getUTCHours() / 6) * 6).padStart(2, "0")}`;
  const searchCacheKey = `${collection}|${modeRaw}|${normSearchBbox.join(",")}|${tvBucket}`;
  const cachedSearch = cacheGet(searchCache, searchCacheKey);
  if (cachedSearch) {
    return NextResponse.json(
      { ...cachedSearch, cacheHit: true },
      {
        headers: {
          "Cache-Control": "public, s-maxage=3600, stale-while-revalidate=86400",
          "X-Neton-Source": "mpc-stac-cache",
        },
      },
    );
  }

  const stacUrl = new URL("https://planetarycomputer.microsoft.com/api/stac/v1/search");
  stacUrl.searchParams.set("collections", collection);
  stacUrl.searchParams.set("bbox", normSearchBbox.join(","));
  stacUrl.searchParams.set("datetime", `${startIso}/${tvMaxIso}`);
  stacUrl.searchParams.set("limit", "24");
  stacUrl.searchParams.set("sortby", "-datetime");

  const safe = assertSafeExternalUrl(stacUrl.toString());
  let upstream: Response | null = null;
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      upstream = await fetch(safe.toString(), {
        headers: { "User-Agent": "Neton-v7-HiRes-Proxy/1.0" },
        signal: AbortSignal.timeout(12000),
        next: { revalidate: 3600 },
      });
      if (upstream.ok || (upstream.status !== 503 && upstream.status !== 504)) break;
    } catch (err) {
      if (attempt === 1) throw err;
    }
  }
  if (!upstream || !upstream.ok) {
    return NextResponse.json(
      { error: `STAC search HTTP ${upstream?.status ?? 502}` },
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
    return NextResponse.json(
      { itemId: null, items: [], collection, mode: modeRaw, note: "No recent items in bbox" },
      { headers: { "Cache-Control": "public, s-maxage=1800, stale-while-revalidate=3600" } },
    );
  }

  // Pick best granule per spatial footprint (up to 4 adjacent granules for seamless coverage).
  const isOptical = collection !== "sentinel-1-rtc";
  const ranked = [...features];
  if (isOptical) {
    const clear15 = ranked.filter((f) => {
      const cc = f.properties?.["eo:cloud_cover"];
      return typeof cc === "number" && cc < 15;
    });
    const clear25 = ranked.filter((f) => {
      const cc = f.properties?.["eo:cloud_cover"];
      return typeof cc === "number" && cc < 25;
    });
    if (clear15.length > 0) {
      // Keep newest ordering among very clear granules
      ranked.splice(0, ranked.length, ...clear15);
    } else if (clear25.length > 0) {
      ranked.splice(0, ranked.length, ...clear25);
    } else {
      ranked.sort((a, b) => {
        const ca = a.properties?.["eo:cloud_cover"] ?? 100;
        const cb = b.properties?.["eo:cloud_cover"] ?? 100;
        return ca - cb;
      });
    }
  }

  const chosenList: StacFeature[] = [];
  const seenFootprints = new Set<string>();
  for (const f of ranked) {
    if (!SAFE_ITEM_ID.test(String(f.id || ""))) continue;
    const fp = bboxFootprintKey(f.bbox);
    if (seenFootprints.has(fp)) continue;
    seenFootprints.add(fp);
    chosenList.push(f);
    if (chosenList.length >= 4) break;
  }
  if (chosenList.length === 0) {
    return NextResponse.json({ error: "Upstream returned invalid item IDs" }, { status: 502 });
  }

  const primary = chosenList[0];
  const cloudCoverPct =
    typeof primary.properties?.["eo:cloud_cover"] === "number"
      ? Number(primary.properties["eo:cloud_cover"].toFixed(1))
      : null;
  const highCloud = isOptical && cloudCoverPct !== null && cloudCoverPct > 25;

  const itemsPayload = chosenList.map((f) => {
    const dualPol = collection === "sentinel-1-rtc" ? hasDualPol(f) : true;
    const polQuery = collection === "sentinel-1-rtc" && !dualPol ? "&pol=vv" : "";
    return {
      itemId: f.id,
      bbox: Array.isArray(f.bbox) && f.bbox.length === 4 ? f.bbox : null,
      acquiredAtUtc: f.properties?.datetime ?? null,
      cloudCoverPct:
        typeof f.properties?.["eo:cloud_cover"] === "number"
          ? Number(f.properties["eo:cloud_cover"].toFixed(1))
          : null,
      polarizations: f.properties?.["sar:polarizations"] ?? (collection === "sentinel-1-rtc" ? (dualPol ? ["VV", "VH"] : ["VV"]) : null),
      tileUrl: `/api/live/hi-res?action=tile&collection=${encodeURIComponent(collection)}&item=${encodeURIComponent(f.id)}&mode=${encodeURIComponent(modeRaw)}${polQuery}&z={z}&x={x}&y={y}`,
    };
  });

  // Register a seamless MPC mosaic when >=2 adjacent granules exist and (for optical) aren't heavily clouded
  let mosaicSearchId: string | null = null;
  let mosaicTileUrl: string | null = null;
  let mosaicCacheHit = false;
  const allDualPol = collection !== "sentinel-1-rtc" || chosenList.every((f) => hasDualPol(f));
  if (chosenList.length >= 2 && allDualPol && !highCloud) {
    const cloudMax = isOptical
      ? cloudCoverPct !== null && cloudCoverPct < 15
        ? 15
        : 25
      : null;
    const union = unionBboxes(chosenList) ?? (normSearchBbox as [number, number, number, number]);
    const reg = await tryRegisterMosaic({
      collection,
      bbox: union,
      startIso,
      tvMaxIso,
      cloudMax,
    });
    mosaicSearchId = reg.searchid;
    mosaicCacheHit = reg.cacheHit;
    if (mosaicSearchId) {
      mosaicTileUrl = `/api/live/hi-res?action=mosaic-tile&collection=${encodeURIComponent(collection)}&searchid=${encodeURIComponent(mosaicSearchId)}&mode=${encodeURIComponent(modeRaw)}&z={z}&x={x}&y={y}`;
    }
  }

  const responsePayload = {
    collection,
    mode: modeRaw,
    itemId: primary.id,
    bbox: primary.bbox && primary.bbox.length === 4 ? primary.bbox : null,
    unionBbox: unionBboxes(chosenList),
    acquiredAtUtc: primary.properties?.datetime ?? null,
    cloudCoverPct,
    highCloud,
    tileUrl: itemsPayload[0].tileUrl,
    mosaicSearchId,
    mosaicTileUrl,
    items: itemsPayload,
    granuleCount: itemsPayload.length,
    cacheHit: mosaicCacheHit,
  };
  cacheSet(searchCache, searchCacheKey, responsePayload, SEARCH_TTL_MS);

  return NextResponse.json(responsePayload, {
    headers: {
      "Cache-Control": "public, s-maxage=3600, stale-while-revalidate=86400",
      "X-Neton-Source": "mpc-stac",
    },
  });
}

function validateTileCoords(params: URLSearchParams): { z: number; x: number; y: number } | null {
  const z = Number(params.get("z"));
  const x = Number(params.get("x"));
  const y = Number(params.get("y"));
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
    return null;
  }
  return { z, x, y };
}

async function handleTile(params: URLSearchParams) {
  const collection = (params.get("collection") || "") as MpcCollection;
  const item = params.get("item") || "";
  const mode = (params.get("mode") || "rgb").toLowerCase() as MpcMode;
  const singlePol = params.get("pol") === "vv";
  const coords = validateTileCoords(params);

  if (!ALLOWED_COLLECTIONS.has(collection)) {
    return NextResponse.json({ error: "Disallowed collection" }, { status: 400 });
  }
  if (!SAFE_ITEM_ID.test(item)) {
    return NextResponse.json({ error: "Invalid item identifier" }, { status: 400 });
  }
  if (!ALL_MODES.has(mode) || !COLLECTION_MODES[collection].has(mode)) {
    return NextResponse.json({ error: "Invalid mode for collection" }, { status: 400 });
  }
  if (!coords) {
    return NextResponse.json({ error: "Tile coordinates out of allowed range (z=8..14)" }, { status: 400 });
  }

  const qs = buildTitilerQuery(collection, mode, singlePol);
  const upstreamUrl = `https://planetarycomputer.microsoft.com/api/data/v1/collections/${collection}/items/${encodeURIComponent(item)}/tiles/WebMercatorQuad/${coords.z}/${coords.x}/${coords.y}@1x.png?${qs}`;
  const res = await fetchUpstreamWithRetry(upstreamUrl);

  if (!res || !res.ok) {
    const status = res?.status === 404 || res?.status === 500 || res?.status === 424 ? 404 : 502;
    return NextResponse.json(
      { error: `TiTiler upstream HTTP ${res?.status ?? 502}` },
      { status },
    );
  }

  const bytes = await res.arrayBuffer();
  return new NextResponse(bytes, {
    status: 200,
    headers: {
      "Content-Type": res.headers.get("content-type") || "image/png",
      ...TILE_CACHE_HEADERS,
    },
  });
}

async function handleMosaicTile(params: URLSearchParams) {
  const collection = (params.get("collection") || "") as MpcCollection;
  const searchid = params.get("searchid") || "";
  const mode = (params.get("mode") || "rgb").toLowerCase() as MpcMode;
  const coords = validateTileCoords(params);

  if (!ALLOWED_COLLECTIONS.has(collection)) {
    return NextResponse.json({ error: "Disallowed collection" }, { status: 400 });
  }
  if (!SAFE_SEARCH_ID.test(searchid)) {
    return NextResponse.json({ error: "Invalid mosaic searchid" }, { status: 400 });
  }
  if (!ALL_MODES.has(mode) || !COLLECTION_MODES[collection].has(mode)) {
    return NextResponse.json({ error: "Invalid mode for collection" }, { status: 400 });
  }
  if (!coords) {
    return NextResponse.json({ error: "Tile coordinates out of allowed range (z=8..14)" }, { status: 400 });
  }

  const qs = buildTitilerQuery(collection, mode, false);
  const upstreamUrl = `https://planetarycomputer.microsoft.com/api/data/v1/mosaic/${encodeURIComponent(searchid)}/tiles/WebMercatorQuad/${coords.z}/${coords.x}/${coords.y}@1x.png?collection=${encodeURIComponent(collection)}&${qs}`;
  const res = await fetchUpstreamWithRetry(upstreamUrl);

  if (!res || !res.ok) {
    const status = res?.status === 404 || res?.status === 500 || res?.status === 424 ? 404 : 502;
    return NextResponse.json(
      { error: `TiTiler mosaic upstream HTTP ${res?.status ?? 502}` },
      { status },
    );
  }

  const bytes = await res.arrayBuffer();
  return new NextResponse(bytes, {
    status: 200,
    headers: {
      "Content-Type": res.headers.get("content-type") || "image/png",
      ...TILE_CACHE_HEADERS,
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
    if (action === "mosaic-tile") return await handleMosaicTile(req.nextUrl.searchParams);
    if (action === "search") return await handleSearch(req.nextUrl.searchParams);
    return NextResponse.json({ error: "Unknown action (search|tile|mosaic-tile)" }, { status: 400 });
  } catch {
    return NextResponse.json({ error: "Hi-res proxy upstream error" }, { status: 502 });
  }
}
