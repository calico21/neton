/**
 * Custom vector SVG satellite icons color-coded by sensor class.
 * Zero external image requests; renders crisply on Cesium BillboardCollection/Entity.
 */

import type { TleRecord } from "@/lib/types";
import { SENSOR_COLORS } from "./orbital_math";

const ICON_CACHE = new Map<string, string>();

export function getSatelliteIconDataUrl(
  sensorClass: TleRecord["sensor_class"],
  selected = false,
): string {
  const key = `${sensorClass}:${selected ? "1" : "0"}`;
  const cached = ICON_CACHE.get(key);
  if (cached) return cached;

  const color = SENSOR_COLORS[sensorClass] ?? "#6C9BC2";
  const stroke = selected ? "#FFFFFF" : "#0B0E12";
  const sw = selected ? 1.8 : 1.1;

  // Sensor-specific payload silhouette facing "UP" (north = 0 deg heading)
  let payload = `<rect x="13" y="12" width="6" height="8" rx="1.2" fill="${color}" stroke="${stroke}" stroke-width="${sw}"/>`;
  if (sensorClass === "SAR_C") {
    // Wide SAR radar antenna bar below bus
    payload = `<rect x="12.5" y="11" width="7" height="9" rx="1" fill="${color}" stroke="${stroke}" stroke-width="${sw}"/>
               <line x1="11" y1="6.5" x2="21" y2="6.5" stroke="${color}" stroke-width="2.4" stroke-linecap="round"/>
               <line x1="16" y1="6.5" x2="16" y2="11" stroke="${stroke}" stroke-width="1"/>`;
  } else if (sensorClass === "OPTICAL_MSI") {
    // Aperture lens ring
    payload = `<rect x="13" y="11.5" width="6" height="9" rx="1.2" fill="${color}" stroke="${stroke}" stroke-width="${sw}"/>
               <circle cx="16" cy="9" r="2.2" fill="#E6E9ED" stroke="${stroke}" stroke-width="0.9"/>`;
  } else if (sensorClass === "ATMOS_TROPOMI") {
    // Wide atmospheric spectrometer wing
    payload = `<polygon points="16,8 20,14 16,21 12,14" fill="${color}" stroke="${stroke}" stroke-width="${sw}"/>`;
  } else if (sensorClass === "VIIRS_THERMAL") {
    // Scanning thermal diamond
    payload = `<rect x="12.5" y="11" width="7" height="10" rx="1" fill="${color}" stroke="${stroke}" stroke-width="${sw}"/>
               <circle cx="16" cy="16" r="1.7" fill="#FFCE8A"/>`;
  }

  const halo = selected
    ? `<circle cx="16" cy="16" r="13.5" fill="none" stroke="${color}" stroke-width="1.4" stroke-opacity="0.85" stroke-dasharray="3 2"/>`
    : "";

  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32">
    ${halo}
    <!-- Solar arrays -->
    <rect x="2.5" y="13.5" width="8.5" height="5" rx="0.8" fill="#1C2938" stroke="${color}" stroke-width="1.1"/>
    <line x1="5.3" y1="13.5" x2="5.3" y2="18.5" stroke="${color}" stroke-width="0.7" stroke-opacity="0.6"/>
    <line x1="8.2" y1="13.5" x2="8.2" y2="18.5" stroke="${color}" stroke-width="0.7" stroke-opacity="0.6"/>
    <rect x="21" y="13.5" width="8.5" height="5" rx="0.8" fill="#1C2938" stroke="${color}" stroke-width="1.1"/>
    <line x1="23.8" y1="13.5" x2="23.8" y2="18.5" stroke="${color}" stroke-width="0.7" stroke-opacity="0.6"/>
    <line x1="26.7" y1="13.5" x2="26.7" y2="18.5" stroke="${color}" stroke-width="0.7" stroke-opacity="0.6"/>
    <line x1="11" y1="16" x2="13" y2="16" stroke="#8FA3B8" stroke-width="1.4"/>
    <line x1="19" y1="16" x2="21" y2="16" stroke="#8FA3B8" stroke-width="1.4"/>
    ${payload}
  </svg>`;

  const url = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
  ICON_CACHE.set(key, url);
  return url;
}
