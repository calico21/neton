/**
 * Pure astronomical solar terminator & subsolar point calculations (zero DOM/Cesium deps).
 * Synchronized strictly to UTC timestamp `T_v` (works identically in Live and Replay).
 */

const DEG2RAD = Math.PI / 180;
const RAD2DEG = 180 / Math.PI;

export interface SubsolarPoint {
  lat: number;
  lon: number;
  declinationDeg: number;
}

/**
 * Compute approximate real subsolar point (lat/lon where Sun is directly at zenith)
 * using NOAA solar position equations (accurate to < 0.05 deg).
 */
export function computeSubsolarPoint(date: Date): SubsolarPoint {
  const ms = date.getTime();
  // Days since J2000.0 (2000-01-01T12:00:00Z)
  const jd = ms / 86_400_000 + 2_440_587.5;
  const n = jd - 2_451_545.0;

  // Mean longitude & mean anomaly (deg)
  const L = (((280.46 + 0.9856474 * n) % 360) + 360) % 360;
  const g = (((357.528 + 0.9856003 * n) % 360) + 360) % 360;
  const gRad = g * DEG2RAD;

  // Ecliptic longitude & obliquity
  const lambda = L + 1.915 * Math.sin(gRad) + 0.02 * Math.sin(2 * gRad);
  const eps = 23.439 - 0.0000004 * n;

  const sinDec = Math.sin(eps * DEG2RAD) * Math.sin(lambda * DEG2RAD);
  const declinationDeg = Math.asin(Math.max(-1, Math.min(1, sinDec))) * RAD2DEG;

  // Right ascension (deg)
  const raDeg =
    Math.atan2(
      Math.cos(eps * DEG2RAD) * Math.sin(lambda * DEG2RAD),
      Math.cos(lambda * DEG2RAD),
    ) * RAD2DEG;

  // Greenwich Mean Sidereal Time (deg)
  const gmstDeg = (((280.46061837 + 360.98564736629 * n) % 360) + 360) % 360;

  // Subsolar longitude = RA - GMST wrapped to [-180, 180]
  let lon = (((raDeg - gmstDeg + 180) % 360) + 360) % 360 - 180;
  if (lon === -180) lon = 180;

  return {
    lat: declinationDeg,
    lon,
    declinationDeg,
  };
}

/**
 * Solar elevation angle (deg) at given (lat, lon) and UTC date.
 * Positive = DAY, Negative = NIGHT.
 */
export function computeSolarElevationDeg(latDeg: number, lonDeg: number, date: Date): number {
  const sub = computeSubsolarPoint(date);
  const phi1 = latDeg * DEG2RAD;
  const phi2 = sub.lat * DEG2RAD;
  const dLam = (lonDeg - sub.lon) * DEG2RAD;
  const cosZ =
    Math.sin(phi1) * Math.sin(phi2) +
    Math.cos(phi1) * Math.cos(phi2) * Math.cos(dLam);
  const zenithRad = Math.acos(Math.max(-1, Math.min(1, cosZ)));
  return 90 - zenithRad * RAD2DEG;
}

export function isDaylightAt(latDeg: number, lonDeg: number, date: Date): boolean {
  return computeSolarElevationDeg(latDeg, lonDeg, date) > 0;
}

/**
 * Smooth twilight night-mask opacity from solar elevation angle (deg).
 * - <= -8°: full night overlay (0.56)
 * - >= +2°: full daylight (0.0)
 * - (-8°, +2°): smoothstep twilight transition
 */
export function computeTerminatorAlpha(elevationDeg: number): number {
  const low = -8.0;
  const high = 2.0;
  if (elevationDeg <= low) return 0.56;
  if (elevationDeg >= high) return 0.0;
  const t = (high - elevationDeg) / (high - low); // 0 at day edge, 1 at night edge
  const smooth = t * t * (3 - 2 * t);
  return 0.56 * smooth;
}

/**
 * Approximate local solar time HH:MM for display in crosshair/inspector telemetry.
 */
export function formatLocalSolarTime(lonDeg: number, date: Date): string {
  const utcMinutes =
    date.getUTCHours() * 60 + date.getUTCMinutes() + date.getUTCSeconds() / 60;
  const solarMinutes = (((utcMinutes + lonDeg * 4) % 1440) + 1440) % 1440;
  const hh = Math.floor(solarMinutes / 60);
  const mm = Math.floor(solarMinutes % 60);
  return `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`;
}

/**
 * Build night-side terminator polygon ring [[lon, lat], ...] covering the dark hemisphere,
 * plus the twilight boundary line across longitudes [-180..180].
 */
export function computeTerminatorGeometry(
  date: Date,
  stepDeg = 4,
): { terminatorLine: [number, number][]; nightPolygon: [number, number][]; subsolar: SubsolarPoint } {
  const subsolar = computeSubsolarPoint(date);
  const decRad = subsolar.declinationDeg * DEG2RAD;
  // Avoid tan(0) blowup near equinoxes by clamping tiny declination
  const tanDec = Math.abs(Math.tan(decRad)) < 1e-3 ? (decRad >= 0 ? 1e-3 : -1e-3) : Math.tan(decRad);

  const line: [number, number][] = [];
  for (let lon = -180; lon <= 180; lon += stepDeg) {
    const haRad = (lon - subsolar.lon) * DEG2RAD;
    const latRad = Math.atan(-Math.cos(haRad) / tanDec);
    const latDeg = Math.max(-85, Math.min(85, latRad * RAD2DEG));
    line.push([lon, Number(latDeg.toFixed(3))]);
  }

  // Close the night polygon toward the dark pole
  const darkPoleLat = subsolar.declinationDeg >= 0 ? -89.5 : 89.5;
  const nightPolygon: [number, number][] = [
    ...line,
    [180, darkPoleLat],
    [-180, darkPoleLat],
    line[0],
  ];

  return { terminatorLine: line, nightPolygon, subsolar };
}
