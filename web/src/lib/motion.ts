import {
  degreesLat,
  degreesLong,
  eciToGeodetic,
  gstime,
  propagate,
  twoline2satrec,
  type SatRec,
} from "satellite.js";
import type { OrbitSat } from "../types/api";

export const EARTH_RADIUS_KM = 6371.0088;
export const KTS_TO_MS = 0.514444;
export const MAX_AIR_EXTRAP_SEC = 180;
export const MAX_SEA_EXTRAP_SEC = 900;

export interface DeadReckonResult {
  lat: number;
  lon: number;
  rawLat: number;
  rawLon: number;
  ageSec: number | null;
  extrapSec: number;
  isExtrapolated: boolean;
  isStale: boolean;
  maxExtrapSec: number;
}

const DEG2RAD = Math.PI / 180;
const RAD2DEG = 180 / Math.PI;

/**
 * Continuous floating-point great-circle dead-reckoning for silky 30–60fps motion.
 * - Never extrapolates backward into the past.
 * - Caps extrapolation strictly at `maxExtrapSec` (<=180s air, <=900s sea).
 * - Leaves stationary targets (speed <= 0.2 m/s) anchored at their exact ping.
 */
export function deadReckon(
  lat: number,
  lon: number,
  headingDeg: number | null | undefined,
  speedMs: number | null | undefined,
  lastSeenIso: string | null | undefined,
  refMs: number,
  maxExtrapSec: number
): DeadReckonResult {
  if (!lastSeenIso) {
    return {
      lat,
      lon,
      rawLat: lat,
      rawLon: lon,
      ageSec: null,
      extrapSec: 0,
      isExtrapolated: false,
      isStale: false,
      maxExtrapSec,
    };
  }
  const fixMs = new Date(lastSeenIso).getTime();
  if (Number.isNaN(fixMs)) {
    return {
      lat,
      lon,
      rawLat: lat,
      rawLon: lon,
      ageSec: null,
      extrapSec: 0,
      isExtrapolated: false,
      isStale: false,
      maxExtrapSec,
    };
  }

  const rawAgeSec = (refMs - fixMs) / 1000;
  const ageSec = Math.max(0, rawAgeSec);
  const isStale = ageSec > maxExtrapSec;
  const spd = speedMs ?? 0;
  const hdg = headingDeg ?? null;

  if (rawAgeSec <= 0 || hdg === null || !Number.isFinite(hdg) || spd <= 0.2) {
    return {
      lat,
      lon,
      rawLat: lat,
      rawLon: lon,
      ageSec: Math.round(ageSec),
      extrapSec: 0,
      isExtrapolated: false,
      isStale,
      maxExtrapSec,
    };
  }

  // Exact fractional seconds so motion glides continuously without 1s stepping
  const extrapSec = Math.min(ageSec, maxExtrapSec);
  const distKm = (spd * extrapSec) / 1000;
  const angularDist = distKm / EARTH_RADIUS_KM;
  const lat1 = lat * DEG2RAD;
  const lon1 = lon * DEG2RAD;
  const brng = hdg * DEG2RAD;

  const sinLat1 = Math.sin(lat1);
  const cosLat1 = Math.cos(lat1);
  const sinD = Math.sin(angularDist);
  const cosD = Math.cos(angularDist);

  const sinLat2 = sinLat1 * cosD + cosLat1 * sinD * Math.cos(brng);
  const lat2 = Math.asin(Math.max(-1, Math.min(1, sinLat2)));
  const lon2 =
    lon1 +
    Math.atan2(
      Math.sin(brng) * sinD * cosLat1,
      cosD - sinLat1 * sinLat2
    );

  let outLon = lon2 * RAD2DEG;
  if (outLon > 180) outLon -= 360;
  if (outLon < -180) outLon += 360;

  return {
    lat: lat2 * RAD2DEG,
    lon: outLon,
    rawLat: lat,
    rawLon: lon,
    ageSec: Math.round(ageSec),
    extrapSec: Math.round(extrapSec),
    isExtrapolated: extrapSec >= 0.05,
    isStale,
    maxExtrapSec,
  };
}

export function formatAgeLabel(dr: DeadReckonResult | undefined): string {
  if (!dr || dr.ageSec === null) return "age unknown";
  const a = dr.ageSec;
  const ageTxt =
    a >= 3600
      ? `${(a / 3600).toFixed(1)}h (${a}s)`
      : a >= 120
        ? `${Math.floor(a / 60)}m${a % 60}s (${a}s)`
        : `${a}s`;
  if (dr.isStale) {
    return dr.isExtrapolated
      ? `STALE · age_sec=${a}s · DR capped +${dr.extrapSec}s`
      : `STALE · age_sec=${a}s (${ageTxt})`;
  }
  if (dr.isExtrapolated) {
    return `DR +${dr.extrapSec}s · age_sec=${a}s`;
  }
  return `FIX · age_sec=${a}s`;
}

// Cache compiled SatRec instances by line1 + line2
const satrecCache = new Map<string, SatRec>();

function getSatrec(line1: string, line2: string): SatRec | null {
  const key = `${line1}|${line2}`;
  const hit = satrecCache.get(key);
  if (hit) return hit;
  try {
    const rec = twoline2satrec(line1, line2);
    if (satrecCache.size > 64) satrecCache.clear();
    satrecCache.set(key, rec);
    return rec;
  } catch {
    return null;
  }
}

function splitAntimeridian(pts: [number, number][]): [number, number][][] {
  if (pts.length === 0) return [];
  const segs: [number, number][][] = [[pts[0]]];
  for (let i = 1; i < pts.length; i++) {
    const prev = pts[i - 1];
    const cur = pts[i];
    if (Math.abs(cur[0] - prev[0]) > 180) {
      segs.push([cur]);
    } else {
      segs[segs.length - 1].push(cur);
    }
  }
  return segs.filter((s) => s.length >= 2);
}

/**
 * Ultra-fast per-frame SGP4 position propagation (~0.03ms for 6 sats).
 * Reuses existing `ground_track_segments` so satellites glide at 30–60fps smoothly.
 */
export function propagateSatellitesPositionFast(orbits: OrbitSat[], atMs: number): OrbitSat[] {
  if (orbits.length === 0) return orbits;
  const nowDate = new Date(atMs);
  const gmstNow = gstime(nowDate);

  return orbits.map((sat) => {
    if (!sat.tle_line1 || !sat.tle_line2) return sat;
    const rec = getSatrec(sat.tle_line1, sat.tle_line2);
    if (!rec) return sat;
    try {
      const pv = propagate(rec, nowDate);
      if (!pv || !pv.position || typeof pv.position === "boolean") return sat;
      const geo = eciToGeodetic(pv.position, gmstNow);
      const lat = degreesLat(geo.latitude);
      const lon = degreesLong(geo.longitude);
      const altKm = geo.height;
      let velKms = sat.vel_kms;
      if (pv.velocity && typeof pv.velocity !== "boolean") {
        const { x, y, z } = pv.velocity;
        velKms = Math.sqrt(x * x + y * y + z * z);
      }
      if (!Number.isFinite(lat) || !Number.isFinite(lon)) return sat;
      return {
        ...sat,
        lat,
        lon,
        alt_km: Number(altKm.toFixed(1)),
        vel_kms: Number(velKms.toFixed(2)),
      };
    } catch {
      return sat;
    }
  });
}

/**
 * Full SGP4 propagation including ±45 min ground track segments (recomputed every ~10s).
 */
export function propagateSatellitesSgp4(
  orbits: OrbitSat[],
  atMs: number,
  trackHalfMin = 45,
  stepSec = 90
): OrbitSat[] {
  if (orbits.length === 0) return orbits;
  const nowDate = new Date(atMs);
  const gmstNow = gstime(nowDate);

  return orbits.map((sat) => {
    if (!sat.tle_line1 || !sat.tle_line2) return sat;
    const rec = getSatrec(sat.tle_line1, sat.tle_line2);
    if (!rec) return sat;

    try {
      const pv = propagate(rec, nowDate);
      if (!pv || !pv.position || typeof pv.position === "boolean") return sat;
      const geo = eciToGeodetic(pv.position, gmstNow);
      const lat = degreesLat(geo.latitude);
      const lon = degreesLong(geo.longitude);
      const altKm = geo.height;
      let velKms = sat.vel_kms;
      if (pv.velocity && typeof pv.velocity !== "boolean") {
        const { x, y, z } = pv.velocity;
        velKms = Math.sqrt(x * x + y * y + z * z);
      }
      if (!Number.isFinite(lat) || !Number.isFinite(lon)) return sat;

      const rawTrack: [number, number][] = [];
      const halfSec = trackHalfMin * 60;
      for (let off = -halfSec; off <= halfSec; off += stepSec) {
        const dPt = new Date(atMs + off * 1000);
        const pvPt = propagate(rec, dPt);
        if (pvPt && pvPt.position && typeof pvPt.position !== "boolean") {
          const gPt = eciToGeodetic(pvPt.position, gstime(dPt));
          const pLat = degreesLat(gPt.latitude);
          const pLon = degreesLong(gPt.longitude);
          if (Number.isFinite(pLat) && Number.isFinite(pLon)) {
            rawTrack.push([Number(pLon.toFixed(3)), Number(pLat.toFixed(3))]);
          }
        }
      }

      return {
        ...sat,
        lat,
        lon,
        alt_km: Number(altKm.toFixed(1)),
        vel_kms: Number(velKms.toFixed(2)),
        ground_track_segments:
          rawTrack.length >= 2 ? splitAntimeridian(rawTrack) : sat.ground_track_segments,
      };
    } catch {
      return sat;
    }
  });
}
