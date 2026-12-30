/**
 * Pure orbital & geospatial helpers for the NETON v7 CesiumJS globe.
 * Zero DOM / window / Cesium runtime dependencies so it is 100% SSR-safe.
 */

import * as satellite from "satellite.js";
import type { SatRec } from "satellite.js";
import type { EdgeChannel, OverpassEvent, SurpriseEvent, TleRecord } from "@/lib/types";

export const SENSOR_COLORS: Record<TleRecord["sensor_class"], string> = {
  SAR_C: "#38BDF8", // cyan
  OPTICAL_MSI: "#10B981", // emerald
  THERMAL_TIRS: "#F59E0B", // amber
  ATMOS_TROPOMI: "#A78BFA", // purple
  VIIRS_THERMAL: "#FB923C", // orange
};

export const EDGE_CHANNEL_COLORS: Record<EdgeChannel, string> = {
  supply_volume: "#38BDF8",
  input_cost: "#F59E0B",
  freight_rate: "#FB923C",
  regulatory_access: "#EF4444",
  revenue_demand: "#10B981",
  substitutability: "#94A3B8",
  epistemic: "#A78BFA",
};

export const LAYER_STYLE: Record<
  string,
  { color: string; label: string; pixelSize: number; shape: "circle" | "diamond" | "triangle" | "square" }
> = {
  portwatch: { color: "#10B981", label: "PORTWATCH", pixelSize: 6, shape: "diamond" },
  ais: { color: "#5EEAD4", label: "AIS", pixelSize: 4, shape: "circle" },
  adsb: { color: "#FCD34D", label: "ADS-B", pixelSize: 4, shape: "triangle" },
  asam: { color: "#FB7185", label: "ASAM", pixelSize: 7, shape: "square" },
  firms: { color: "#FB923C", label: "FIRMS", pixelSize: 5, shape: "circle" },
};

export interface GeodeticPoint {
  lon: number;
  lat: number;
  altMeters: number;
}

export interface SatRecEntry {
  record: TleRecord;
  satrec: SatRec;
  shortLabel: string;
  colorHex: string;
  swathRadiusMeters: number;
}

export interface OrbitTrackSegments {
  past: GeodeticPoint[][];
  future: GeodeticPoint[][];
}

export function normalizeLonDeg(lon: number): number {
  let wrapped = ((lon + 180) % 360 + 360) % 360 - 180;
  if (wrapped === -180 && lon > 0) wrapped = 180;
  return wrapped;
}

export function clampLatDeg(lat: number): number {
  return Math.max(-89.999, Math.min(89.999, lat));
}

export function computeShortCallsign(name: string): string {
  const clean = name.trim().toUpperCase().replace(/\s+/g, " ");
  if (!clean) return "SAT";
  const aliases: Array<[RegExp, string]> = [
    [/SENTINEL[- ]?1A/, "S1A"],
    [/SENTINEL[- ]?1B/, "S1B"],
    [/SENTINEL[- ]?1C/, "S1C"],
    [/SENTINEL[- ]?2A/, "S2A"],
    [/SENTINEL[- ]?2B/, "S2B"],
    [/SENTINEL[- ]?2C/, "S2C"],
    [/SENTINEL[- ]?3A/, "S3A"],
    [/SENTINEL[- ]?3B/, "S3B"],
    [/SENTINEL[- ]?5P/, "S5P"],
    [/LANDSAT[- ]?9/, "L9"],
    [/LANDSAT[- ]?8/, "L8"],
    [/SUOMI[- ]?NPP/, "SNPP"],
    [/NOAA[- ]?20/, "N20"],
    [/NOAA[- ]?21/, "N21"],
    [/TERRA/, "TERRA"],
    [/AQUA/, "AQUA"],
  ];
  for (const [pattern, label] of aliases) {
    if (pattern.test(clean)) return label;
  }
  const tokens = clean.split(" ");
  if (tokens.length >= 2 && tokens[1].length <= 4) {
    return `${tokens[0].slice(0, 5)}-${tokens[1]}`;
  }
  return clean.slice(0, 9);
}

export function compileSatRecs(tles: TleRecord[]): SatRecEntry[] {
  const compiled: SatRecEntry[] = [];
  for (const record of tles) {
    if (!record.line1?.trim() || !record.line2?.trim()) continue;
    try {
      const satrec = satellite.twoline2satrec(record.line1.trim(), record.line2.trim());
      if (satrec.error !== 0) continue;
      const swathKm = Number.isFinite(record.swath_km) && record.swath_km > 0 ? record.swath_km : 200;
      compiled.push({
        record,
        satrec,
        shortLabel: computeShortCallsign(record.name),
        colorHex: SENSOR_COLORS[record.sensor_class] ?? "#38BDF8",
        swathRadiusMeters: Math.max(25_000, (swathKm / 2) * 1000),
      });
    } catch {
      // Skip unparseable TLE records without failing the constellation.
    }
  }
  return compiled;
}

export function propagateGeodetic(satrec: SatRec, date: Date): GeodeticPoint | null {
  try {
    const pv = satellite.propagate(satrec, date);
    if (!pv.position || typeof pv.position === "boolean") return null;
    const gmst = satellite.gstime(date);
    const geo = satellite.eciToGeodetic(pv.position, gmst);
    const lon = normalizeLonDeg(satellite.degreesLong(geo.longitude));
    const lat = clampLatDeg(satellite.degreesLat(geo.latitude));
    const altMeters = geo.height * 1000;
    if (
      !Number.isFinite(lon) ||
      !Number.isFinite(lat) ||
      !Number.isFinite(altMeters) ||
      altMeters < -50_000 ||
      altMeters > 100_000_000
    ) {
      return null;
    }
    return { lon, lat, altMeters };
  } catch {
    return null;
  }
}

/**
 * Splits a sequence of geodetic coordinates whenever longitude jumps > 180 deg
 * so polylines never streak across the antimeridian.
 */
export function splitAntimeridianSegments(points: GeodeticPoint[]): GeodeticPoint[][] {
  if (points.length < 2) return [];
  const segments: GeodeticPoint[][] = [];
  let current: GeodeticPoint[] = [points[0]];

  for (let i = 1; i < points.length; i++) {
    const prev = points[i - 1];
    const next = points[i];
    if (Math.abs(next.lon - prev.lon) > 180) {
      if (current.length >= 2) segments.push(current);
      current = [next];
    } else {
      current.push(next);
    }
  }
  if (current.length >= 2) segments.push(current);
  return segments;
}

export function computeOrbitTracks(
  satrec: SatRec,
  centerDate: Date,
  pastMinutes = 45,
  futureMinutes = 65,
  stepMinutes = 1.5,
): OrbitTrackSegments {
  const centerMs = centerDate.getTime();
  const pastPts: GeodeticPoint[] = [];
  const futurePts: GeodeticPoint[] = [];

  for (let m = -pastMinutes; m < 0; m += stepMinutes) {
    const p = propagateGeodetic(satrec, new Date(centerMs + m * 60_000));
    if (p) pastPts.push(p);
  }
  const nowPt = propagateGeodetic(satrec, centerDate);
  if (nowPt) {
    pastPts.push(nowPt);
    futurePts.push(nowPt);
  }
  for (let m = stepMinutes; m <= futureMinutes; m += stepMinutes) {
    const p = propagateGeodetic(satrec, new Date(centerMs + m * 60_000));
    if (p) futurePts.push(p);
  }
  // Ensure exact +futureMinutes endpoint if step doesn't divide evenly.
  const endPt = propagateGeodetic(satrec, new Date(centerMs + futureMinutes * 60_000));
  if (endPt && futurePts.length > 0) {
    futurePts.push(endPt);
  }

  return {
    past: splitAntimeridianSegments(pastPts),
    future: splitAntimeridianSegments(futurePts),
  };
}

/**
 * Generates spherical great-circle arc segments arched gently above the globe
 * and split cleanly across the antimeridian.
 */
export function buildGreatCircleArc(
  lat1Deg: number,
  lon1Deg: number,
  lat2Deg: number,
  lon2Deg: number,
  steps = 28,
): GeodeticPoint[][] {
  const deg2rad = Math.PI / 180;
  const rad2deg = 180 / Math.PI;

  const phi1 = lat1Deg * deg2rad;
  const lam1 = lon1Deg * deg2rad;
  const phi2 = lat2Deg * deg2rad;
  const lam2 = lon2Deg * deg2rad;

  const x1 = Math.cos(phi1) * Math.cos(lam1);
  const y1 = Math.cos(phi1) * Math.sin(lam1);
  const z1 = Math.sin(phi1);

  const x2 = Math.cos(phi2) * Math.cos(lam2);
  const y2 = Math.cos(phi2) * Math.sin(lam2);
  const z2 = Math.sin(phi2);

  const dot = Math.max(-1, Math.min(1, x1 * x2 + y1 * y2 + z1 * z2));
  const omega = Math.acos(dot);
  if (omega < 1e-4) return [];

  const sinOmega = Math.sin(omega);
  // Subtle height arch proportional to angular span (40 km .. 1,100 km).
  const peakHeightM = Math.min(1_100_000, Math.max(40_000, omega * 580_000));

  const points: GeodeticPoint[] = [];
  for (let i = 0; i <= steps; i++) {
    const t = i / steps;
    let x: number;
    let y: number;
    let z: number;
    if (sinOmega < 1e-5) {
      x = x1 + (x2 - x1) * t;
      y = y1 + (y2 - y1) * t;
      z = z1 + (z2 - z1) * t;
    } else {
      const a = Math.sin((1 - t) * omega) / sinOmega;
      const b = Math.sin(t * omega) / sinOmega;
      x = a * x1 + b * x2;
      y = a * y1 + b * y2;
      z = a * z1 + b * z2;
    }
    const len = Math.sqrt(x * x + y * y + z * z) || 1;
    const lat = clampLatDeg(Math.asin(Math.max(-1, Math.min(1, z / len))) * rad2deg);
    const lon = normalizeLonDeg(Math.atan2(y, x) * rad2deg);
    const altMeters = Math.sin(Math.PI * t) * peakHeightM + 8_000;
    points.push({ lon, lat, altMeters });
  }

  return splitAntimeridianSegments(points);
}

export function computeMinutesUntilPass(nextPass: OverpassEvent | undefined, refMs: number): number | null {
  if (!nextPass?.aos_utc) return null;
  const aosMs = Date.parse(nextPass.aos_utc);
  if (!Number.isFinite(aosMs)) return null;
  return (aosMs - refMs) / 60_000;
}

export function getRoiColorHex(params: {
  mode: "surprise" | "countdown";
  event: SurpriseEvent | undefined;
  nextPass: OverpassEvent | undefined;
  refMs: number;
}): { hex: string; label: string } {
  const { mode, event, nextPass, refMs } = params;
  if (mode === "surprise") {
    if (!event) return { hex: "#64748B", label: "NO EVT" };
    const score = event.max_abs_surprise;
    if (score >= 2.0) return { hex: "#EF4444", label: `Z ${score.toFixed(1)}` };
    if (score >= 1.0) return { hex: "#F59E0B", label: `Z ${score.toFixed(1)}` };
    return { hex: "#38BDF8", label: `Z ${score.toFixed(1)}` };
  }

  const mins = computeMinutesUntilPass(nextPass, refMs);
  if (mins === null) return { hex: "#64748B", label: "NO PASS" };
  if (mins < 0) return { hex: "#10B981", label: "LIVE PASS" };
  if (mins < 60) return { hex: "#10B981", label: `T-${Math.round(mins)}m` };
  if (mins < 360) {
    const h = Math.floor(mins / 60);
    const m = Math.round(mins % 60);
    return { hex: "#38BDF8", label: `T-${h}h${String(m).padStart(2, "0")}m` };
  }
  const h = Math.round(mins / 60);
  return { hex: "#64748B", label: `T-${h}h` };
}

export function formatUtcClock(ms: number): string {
  const d = new Date(ms);
  const iso = d.toISOString();
  return `${iso.slice(0, 10)} ${iso.slice(11, 19)} UTC`;
}

export function formatCoord(deg: number, pos: string, neg: string): string {
  const hemi = deg >= 0 ? pos : neg;
  return `${Math.abs(deg).toFixed(2)}°${hemi}`;
}

export function formatAltKm(altMeters: number): string {
  const km = altMeters / 1000;
  if (km >= 1000) return `${(km / 1000).toFixed(2)}k km`;
  return `${Math.round(km)} km`;
}

/**
 * Strips closing duplicate vertex and validates coordinates for Cesium PolygonHierarchy.
 */
export function normalizePolygonRing(ring: [number, number][]): number[] {
  if (!ring || ring.length < 3) return [];
  const cleaned: [number, number][] = [];
  for (const pt of ring) {
    if (!Array.isArray(pt) || pt.length < 2) continue;
    const lon = pt[0];
    const lat = pt[1];
    if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue;
    cleaned.push([normalizeLonDeg(lon), clampLatDeg(lat)]);
  }
  if (cleaned.length >= 4) {
    const first = cleaned[0];
    const last = cleaned[cleaned.length - 1];
    if (Math.abs(first[0] - last[0]) < 1e-6 && Math.abs(first[1] - last[1]) < 1e-6) {
      cleaned.pop();
    }
  }
  if (cleaned.length < 3) return [];
  const flat: number[] = [];
  for (const [lon, lat] of cleaned) {
    flat.push(lon, lat);
  }
  return flat;
}
