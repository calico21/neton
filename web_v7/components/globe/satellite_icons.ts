/**
 * Flat monochrome minimalist SVG satellite icons (white / silver-gray bus + dual solar wings).
 * Zero external image requests, zero neon/sensor colors, zero glow.
 */

import type { TleRecord } from "@/lib/types";

const ICON_CACHE = new Map<string, string>();

export function getSatelliteIconDataUrl(
  sensorClass: TleRecord["sensor_class"],
  selected = false,
): string {
  const key = `mono:${sensorClass}:${selected ? "1" : "0"}`;
  const cached = ICON_CACHE.get(key);
  if (cached) return cached;

  const busFill = selected ? "#FFFFFF" : "#E6E9ED";
  const wingFill = "#15181D";
  const wingStroke = selected ? "#FFFFFF" : "#D8DCE2";
  const boomStroke = selected ? "#FFFFFF" : "#9FA6B2";
  const busStroke = "#050709";

  // Subtle geometric silhouette cue keeping strictly monochrome white/silver tones
  let antenna = "";
  if (sensorClass === "SAR_C") {
    antenna = `<line x1="11.5" y1="9.5" x2="20.5" y2="9.5" stroke="${busFill}" stroke-width="1.6" stroke-linecap="round"/>
               <line x1="16" y1="9.5" x2="16" y2="12" stroke="${boomStroke}" stroke-width="1"/>`;
  } else if (sensorClass === "OPTICAL_MSI") {
    antenna = `<circle cx="16" cy="16" r="1.4" fill="#15181D" stroke="${wingStroke}" stroke-width="0.7"/>`;
  } else if (sensorClass === "THERMAL_TIRS" || sensorClass === "VIIRS_THERMAL") {
    antenna = `<rect x="14.6" y="14.6" width="2.8" height="2.8" rx="0.4" fill="#15181D"/>`;
  } else if (sensorClass === "ATMOS_TROPOMI") {
    antenna = `<line x1="16" y1="9.8" x2="16" y2="12" stroke="${boomStroke}" stroke-width="1"/>
               <circle cx="16" cy="9.2" r="1.1" fill="${busFill}"/>`;
  }

  const halo = selected
    ? `<circle cx="16" cy="16" r="13.5" fill="none" stroke="#FFFFFF" stroke-width="1.25" stroke-opacity="0.95"/>`
    : "";

  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32">
    ${halo}
    <rect x="2.5" y="13.6" width="8.5" height="4.8" rx="0.6" fill="${wingFill}" stroke="${wingStroke}" stroke-width="0.95"/>
    <line x1="5.3" y1="13.6" x2="5.3" y2="18.4" stroke="${wingStroke}" stroke-width="0.6" stroke-opacity="0.5"/>
    <line x1="8.2" y1="13.6" x2="8.2" y2="18.4" stroke="${wingStroke}" stroke-width="0.6" stroke-opacity="0.5"/>
    <rect x="21" y="13.6" width="8.5" height="4.8" rx="0.6" fill="${wingFill}" stroke="${wingStroke}" stroke-width="0.95"/>
    <line x1="23.8" y1="13.6" x2="23.8" y2="18.4" stroke="${wingStroke}" stroke-width="0.6" stroke-opacity="0.5"/>
    <line x1="26.7" y1="13.6" x2="26.7" y2="18.4" stroke="${wingStroke}" stroke-width="0.6" stroke-opacity="0.5"/>
    <line x1="11" y1="16" x2="13" y2="16" stroke="${boomStroke}" stroke-width="1.15"/>
    <line x1="19" y1="16" x2="21" y2="16" stroke="${boomStroke}" stroke-width="1.15"/>
    <rect x="13" y="12.2" width="6" height="7.6" rx="0.9" fill="${busFill}" stroke="${busStroke}" stroke-width="0.85"/>
    ${antenna}
  </svg>`;

  const url = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
  ICON_CACHE.set(key, url);
  return url;
}
