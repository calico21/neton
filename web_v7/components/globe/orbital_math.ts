/**
 * Pure orbital & geospatial helpers for the Neton v7 CesiumJS globe.
 * Zero DOM / window / Cesium runtime dependencies so it is 100% SSR-safe.
 */

import * as satellite from "satellite.js";
import type { SatRec } from "satellite.js";
import type { EdgeChannel, OverpassEvent, SurpriseEvent, TleRecord } from "@/lib/types";
import { GLOBE_THEME } from "./globe_theme";

// Muted cartographic palette sourced from GLOBE_THEME (zero neon glow)
export const SENSOR_COLORS: Record<TleRecord["sensor_class"], string> = {
  SAR_C: GLOBE_THEME.sensors.SAR_C,
  OPTICAL_MSI: GLOBE_THEME.sensors.OPTICAL_MSI,
  THERMAL_TIRS: GLOBE_THEME.sensors.THERMAL_TIRS,
  ATMOS_TROPOMI: GLOBE_THEME.sensors.ATMOS_TROPOMI,
  VIIRS_THERMAL: GLOBE_THEME.sensors.VIIRS_THERMAL,
};

export const EDGE_CHANNEL_COLORS: Record<EdgeChannel, string> = {
  supply_volume: GLOBE_THEME.categories.port,
  input_cost: GLOBE_THEME.categories.energy,
  freight_rate: GLOBE_THEME.sensors.VIIRS_THERMAL,
  regulatory_access: GLOBE_THEME.categories.chokepoint,
  revenue_demand: GLOBE_THEME.categories.ai_power_space,
  substitutability: "#838E9E",
  epistemic: GLOBE_THEME.categories.semiconductor,
};

export const LAYER_STYLE: Record<
  string,
  { color: string; label: string; pixelSize: number; shape: "circle" | "diamond" | "triangle" | "square" }
> = {
  portwatch: { color: GLOBE_THEME.sensors.OPTICAL_MSI, label: "PortWatch", pixelSize: 6, shape: "diamond" },
  ais: { color: GLOBE_THEME.categories.minerals, label: "AIS", pixelSize: 4, shape: "circle" },
  adsb: { color: GLOBE_THEME.sensors.THERMAL_TIRS, label: "ADS-B", pixelSize: 4, shape: "triangle" },
  asam: { color: GLOBE_THEME.hazards.usgsMajor, label: "ASAM", pixelSize: 7, shape: "square" },
  firms: { color: GLOBE_THEME.sensors.VIIRS_THERMAL, label: "FIRMS", pixelSize: 5, shape: "circle" },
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
  let wrapped = (((lon + 180) % 360) + 360) % 360 - 180;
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
        colorHex: SENSOR_COLORS[record.sensor_class] ?? GLOBE_THEME.sensors.SAR_C,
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
  const endPt = propagateGeodetic(satrec, new Date(centerMs + futureMinutes * 60_000));
  if (endPt && futurePts.length > 0) {
    futurePts.push(endPt);
  }

  return {
    past: splitAntimeridianSegments(pastPts),
    future: splitAntimeridianSegments(futurePts),
  };
}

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
  // Low, subtle parabolic lift hugging the globe (<= 165 km on long transoceanic links)
  const peakHeightM = Math.min(165_000, Math.max(14_000, omega * 95_000));
  const minSteps = Math.max(steps, omega > 0.6 ? 48 : 28);

  const points: GeodeticPoint[] = [];
  for (let i = 0; i <= minSteps; i++) {
    const t = i / minSteps;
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
    if (!event) return { hex: "#838E9E", label: "No event" };
    const score = event.max_abs_surprise;
    if (score >= 2.0) return { hex: GLOBE_THEME.roi.shockHighColor, label: `ν ${score.toFixed(1)}` };
    if (score >= 1.0) return { hex: GLOBE_THEME.roi.shockMedColor, label: `ν ${score.toFixed(1)}` };
    return { hex: GLOBE_THEME.sensors.SAR_C, label: `ν ${score.toFixed(1)}` };
  }

  const mins = computeMinutesUntilPass(nextPass, refMs);
  if (mins === null) return { hex: "#838E9E", label: "No pass" };
  if (mins < 0) return { hex: GLOBE_THEME.sensors.OPTICAL_MSI, label: "In pass" };
  if (mins < 60) return { hex: GLOBE_THEME.sensors.OPTICAL_MSI, label: `T-${Math.round(mins)}m` };
  if (mins < 360) {
    const h = Math.floor(mins / 60);
    const m = Math.round(mins % 60);
    return { hex: GLOBE_THEME.sensors.SAR_C, label: `T-${h}h${String(m).padStart(2, "0")}m` };
  }
  const h = Math.round(mins / 60);
  return { hex: "#838E9E", label: `T-${h}h` };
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
  if (altMeters < 1000) return `${Math.max(0, Math.round(altMeters))} m`;
  const km = altMeters / 1000;
  if (km >= 1000) return `${(km / 1000).toFixed(2)}k km`;
  if (km < 10) return `${km.toFixed(1)} km`;
  return `${Math.round(km)} km`;
}

/**
 * Strips closing duplicate vertex and validates coordinates for Cesium Polygon/Polyline.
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

// -----------------------------------------------------------------------------
// Haversine, Waypoint Maritime Arcs & SGP4 Pass Prediction (320+ Global Atlas)
// -----------------------------------------------------------------------------

const EARTH_RADIUS_KM = 6371.0;

export function haversineKm(lat1: number, lon1: number, lat2: number, lon2: number): number {
  const toRad = Math.PI / 180;
  const dLat = (lat2 - lat1) * toRad;
  let dLon = lon2 - lon1;
  if (dLon > 180) dLon -= 360;
  else if (dLon < -180) dLon += 360;
  const dLonRad = dLon * toRad;
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(lat1 * toRad) * Math.cos(lat2 * toRad) * Math.sin(dLonRad / 2) ** 2;
  return 2 * EARTH_RADIUS_KM * Math.asin(Math.min(1, Math.sqrt(a)));
}

export function findNearestRoi<T extends { lat: number; lon: number }>(
  lat: number,
  lon: number,
  rois: T[],
): { roi: T; distanceKm: number } | null {
  if (!rois.length) return null;
  let best = rois[0];
  let bestDist = haversineKm(lat, lon, best.lat, best.lon);
  for (let i = 1; i < rois.length; i++) {
    const d = haversineKm(lat, lon, rois[i].lat, rois[i].lon);
    if (d < bestDist) {
      bestDist = d;
      best = rois[i];
    }
  }
  return { roi: best, distanceKm: bestDist };
}

/**
 * Smooth maritime oceanic waypoints using 3 passes of Chaikin corner-cutting
 * (preserving exact start/end ports and unwrapping across the antimeridian),
 * then subdivide along spherical curvature hugging the ocean at 8–35 km.
 */
export function buildWaypointArc(
  waypoints: [number, number][],
  baseHeightM = 14_000,
): GeodeticPoint[][] {
  if (!waypoints || waypoints.length < 2) return [];

  // Filter finite points and unwrap longitudes continuously to avoid antimeridian snaps
  const unwrapped: Array<[number, number]> = [];
  for (const [lon, lat] of waypoints) {
    if (!Number.isFinite(lon) || !Number.isFinite(lat)) continue;
    if (unwrapped.length === 0) {
      unwrapped.push([lon, clampLatDeg(lat)]);
    } else {
      let adjLon = lon;
      const prevLon = unwrapped[unwrapped.length - 1][0];
      while (adjLon - prevLon > 180) adjLon -= 360;
      while (adjLon - prevLon < -180) adjLon += 360;
      unwrapped.push([adjLon, clampLatDeg(lat)]);
    }
  }
  if (unwrapped.length < 2) return [];

  // 3 passes of Chaikin corner-cutting spline smoothing (eliminates rigid Dijkstra elbows)
  let smoothed = unwrapped;
  for (let pass = 0; pass < 3; pass++) {
    if (smoothed.length < 3) break;
    const next: Array<[number, number]> = [smoothed[0]];
    for (let i = 0; i < smoothed.length - 1; i++) {
      const [x0, y0] = smoothed[i];
      const [x1, y1] = smoothed[i + 1];
      next.push([x0 * 0.75 + x1 * 0.25, y0 * 0.75 + y1 * 0.25]);
      next.push([x0 * 0.25 + x1 * 0.75, y0 * 0.25 + y1 * 0.75]);
    }
    next.push(smoothed[smoothed.length - 1]);
    smoothed = next;
  }

  // Subdivide any remaining segment longer than ~2 deg (~220 km) so lines hug Earth smoothly
  const dense: GeodeticPoint[] = [];
  const totalSegs = smoothed.length - 1;
  let runningIdx = 0;
  for (let i = 0; i < totalSegs; i++) {
    const [x0, y0] = smoothed[i];
    const [x1, y1] = smoothed[i + 1];
    const distKm = haversineKm(y0, normalizeLonDeg(x0), y1, normalizeLonDeg(x1));
    const sub = Math.max(1, Math.min(6, Math.ceil(distKm / 240)));
    for (let s = i === 0 ? 0 : 1; s <= sub; s++) {
      const t = s / sub;
      const lon = normalizeLonDeg(x0 + (x1 - x0) * t);
      const lat = clampLatDeg(y0 + (y1 - y0) * t);
      const frac = totalSegs > 0 ? Math.min(1, runningIdx / Math.max(1, totalSegs * 1.4)) : 0.5;
      // Gentle nautical height hugging ocean surface (8–35 km)
      const altMeters = baseHeightM + Math.sin(Math.PI * Math.min(1, frac)) * 18_000;
      dense.push({ lon, lat, altMeters });
      runningIdx++;
    }
  }
  return splitAntimeridianSegments(dense);
}

export interface SatelliteTelemetry {
  altKm: number;
  speedKmS: number;
  inclinationDeg: number;
  headingDeg: number;
  lat: number;
  lon: number;
}

export function computeSatelliteTelemetry(satrec: SatRec, date: Date): SatelliteTelemetry | null {
  try {
    const pv = satellite.propagate(satrec, date);
    if (!pv.position || typeof pv.position === "boolean" || !pv.velocity || typeof pv.velocity === "boolean") {
      return null;
    }
    const gmst = satellite.gstime(date);
    const geo = satellite.eciToGeodetic(pv.position, gmst);
    const speedKmS = Math.sqrt(
      pv.velocity.x ** 2 + pv.velocity.y ** 2 + pv.velocity.z ** 2,
    );
    const lat = clampLatDeg(satellite.degreesLat(geo.latitude));
    const lon = normalizeLonDeg(satellite.degreesLong(geo.longitude));

    // Estimate ground track heading from +10s sample
    let headingDeg = 0;
    const ahead = propagateGeodetic(satrec, new Date(date.getTime() + 10_000));
    if (ahead) {
      const dLon = (ahead.lon - lon) * Math.cos(((lat + ahead.lat) * 0.5 * Math.PI) / 180);
      const dLat = ahead.lat - lat;
      headingDeg = ((Math.atan2(dLon, dLat) * 180) / Math.PI + 360) % 360;
    }

    return {
      altKm: Number(geo.height.toFixed(1)),
      speedKmS: Number(speedKmS.toFixed(2)),
      inclinationDeg: Number(((satrec.inclo * 180) / Math.PI).toFixed(2)),
      headingDeg: Number(headingDeg.toFixed(1)),
      lat,
      lon,
    };
  } catch {
    return null;
  }
}

export interface RoiPassPrediction {
  noradId: number;
  satName: string;
  sensorClass: TleRecord["sensor_class"];
  tcaUtc: string;
  inMinutes: number;
  minDistKm: number;
}

/**
 * Real SGP4 coarse-to-fine next-pass predictor for ANY ROI on Earth.
 * Uses each satellite's true swath half-width (+ generous margin for look angle).
 */
export function computeNextPassesForRoi(
  sats: SatRecEntry[],
  lat: number,
  lon: number,
  refDate: Date,
  horizonHours = 72,
): { nextS2: RoiPassPrediction | null; nextS1: RoiPassPrediction | null; upcoming: RoiPassPrediction[] } {
  const refMs = refDate.getTime();
  const s2Matches: RoiPassPrediction[] = [];
  const s1Matches: RoiPassPrediction[] = [];
  const allMatches: RoiPassPrediction[] = [];

  for (const s of sats) {
    const isS2 = /^SENTINEL[- ]?2/i.test(s.record.name);
    const isS1 = /^SENTINEL[- ]?1/i.test(s.record.name);
    const halfSwathKm = Math.max(120, s.record.swath_km * 0.55);
    const stepMin = isS1 || isS2 ? 2.5 : 4;
    const totalSteps = Math.floor((horizonHours * 60) / stepMin);
    let bestDist = Number.POSITIVE_INFINITY;
    let bestMs = 0;

    for (let i = 1; i <= totalSteps; i++) {
      const tMs = refMs + i * stepMin * 60_000;
      const geo = propagateGeodetic(s.satrec, new Date(tMs));
      if (!geo) continue;
      // Fast latitude gate before haversine
      if (Math.abs(geo.lat - lat) > 12) continue;
      const dKm = haversineKm(lat, lon, geo.lat, geo.lon);
      if (dKm <= halfSwathKm) {
        if (dKm < bestDist) {
          bestDist = dKm;
          bestMs = tMs;
        }
      } else if (bestDist < Number.POSITIVE_INFINITY) {
        const pred: RoiPassPrediction = {
          noradId: s.record.norad_id,
          satName: s.record.name,
          sensorClass: s.record.sensor_class,
          tcaUtc: new Date(bestMs).toISOString(),
          inMinutes: Math.max(0, Math.round((bestMs - refMs) / 60_000)),
          minDistKm: Math.round(bestDist),
        };
        allMatches.push(pred);
        if (isS2) s2Matches.push(pred);
        if (isS1) s1Matches.push(pred);
        break;
      }
    }
  }

  allMatches.sort((a, b) => a.inMinutes - b.inMinutes);
  s2Matches.sort((a, b) => a.inMinutes - b.inMinutes);
  s1Matches.sort((a, b) => a.inMinutes - b.inMinutes);

  return {
    nextS2: s2Matches[0] ?? null,
    nextS1: s1Matches[0] ?? null,
    upcoming: allMatches.slice(0, 6),
  };
}

export interface SatRoiCrossing {
  roiId: string;
  roiName: string;
  category: string;
  inMinutes: number;
  tcaUtc: string;
  distKm: number;
}

/**
 * Predict which ROIs (among 320+ Atlas ROIs) a selected satellite crosses within next `horizonHours`.
 */
export function computeUpcomingRoisForSatellite(
  entry: SatRecEntry,
  rois: Array<{ roi_id: string; name: string; category: string; lat: number; lon: number; importance?: number }>,
  refDate: Date,
  horizonHours = 24,
  limit = 14,
): SatRoiCrossing[] {
  const refMs = refDate.getTime();
  const radiusKm = Math.min(750, Math.max(160, entry.record.swath_km * 0.55));
  const latGateDeg = radiusKm / 100 + 2;
  const seen = new Map<string, SatRoiCrossing>();
  const stepMin = 2.5;
  const totalSteps = Math.floor((horizonHours * 60) / stepMin);

  for (let i = 1; i <= totalSteps; i++) {
    const tMs = refMs + i * stepMin * 60_000;
    const geo = propagateGeodetic(entry.satrec, new Date(tMs));
    if (!geo) continue;
    for (const r of rois) {
      if (Math.abs(geo.lat - r.lat) > latGateDeg) continue;
      if (seen.has(r.roi_id)) continue;
      const dKm = haversineKm(r.lat, r.lon, geo.lat, geo.lon);
      if (dKm <= radiusKm) {
        seen.set(r.roi_id, {
          roiId: r.roi_id,
          roiName: r.name,
          category: r.category,
          inMinutes: Math.max(0, Math.round((tMs - refMs) / 60_000)),
          tcaUtc: new Date(tMs).toISOString(),
          distKm: Math.round(dKm),
        });
      }
    }
    if (seen.size >= limit * 2) break;
  }

  return Array.from(seen.values())
    .sort((a, b) => a.inMinutes - b.inMinutes)
    .slice(0, limit);
}

export function formatMinutesCompact(minutes: number): string {
  if (minutes < 60) return `${minutes}m`;
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  if (h >= 48) return `${Math.floor(h / 24)}d ${h % 24}h`;
  return `${h}h ${String(m).padStart(2, "0")}m`;
}

/**
 * Compute 4 geodesic ground quadrilateral corners [NW, NE, SE, SW] centered on
 * the sub-satellite point and rotated by the satellite's orbital ground-track heading.
 */
export function computeFootprintCorners(
  latDeg: number,
  lonDeg: number,
  halfSizeMeters: number,
  headingDeg = 0,
): Array<{ lat: number; lon: number }> {
  const R = 6_371_008.8;
  const deg2rad = Math.PI / 180;
  const rad2deg = 180 / Math.PI;
  const phi1 = latDeg * deg2rad;
  const lam1 = lonDeg * deg2rad;
  const sinPhi1 = Math.sin(phi1);
  const cosPhi1 = Math.cos(phi1);
  const diagMeters = halfSizeMeters * Math.SQRT2;
  const angDist = diagMeters / R;
  const sinD = Math.sin(angDist);
  const cosD = Math.cos(angDist);

  const relBearings = [-45, 45, 135, 225];
  return relBearings.map((rel) => {
    const theta = (headingDeg + rel) * deg2rad;
    const phi2 = Math.asin(
      Math.max(-1, Math.min(1, sinPhi1 * cosD + cosPhi1 * sinD * Math.cos(theta))),
    );
    const lam2 =
      lam1 +
      Math.atan2(
        Math.sin(theta) * sinD * cosPhi1,
        cosD - sinPhi1 * Math.sin(phi2),
      );
    return {
      lat: clampLatDeg(phi2 * rad2deg),
      lon: normalizeLonDeg(lam2 * rad2deg),
    };
  });
}
