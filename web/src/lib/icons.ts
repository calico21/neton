function svgUrl(svg: string): string {
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

export interface IconSpec {
  url: string;
  width: number;
  height: number;
  anchorX: number;
  anchorY: number;
  mask: false;
}

function makeIcon(svgBody: string, size = 64): IconSpec {
  const half = size / 2;
  return {
    url: svgUrl(
      `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 32 32" fill="none">${svgBody}</svg>`
    ),
    width: size,
    height: size,
    anchorX: half,
    anchorY: half,
    mask: false,
  };
}

/**
 * Refined 64×64 Retina CAD Tactical Iconography
 * - Cool Bone:       #DCE3EC (civil aircraft, satellites, active glyphs)
 * - Steel Slate:     #8EA2B8 (vessels, infra edges, supporting events)
 * - Champagne Sand:  #C9B38C (military / tanker / watch — zero garish orange)
 * - Muted Crimson:   #D13D45 (critical alerts, OFAC, emergency squawk)
 */
export const ICONS = {
  // Sleek ultra-sharp civil jet silhouette
  aircraftCivil: makeIcon(
    `<path d="M16 3.6L17.3 12.6L27.8 18.4V19.9L17.1 16.4L16.9 24.1L20.3 26.6V27.9L16 26.6L11.7 27.9V26.6L15.1 24.1L14.9 16.4L4.2 19.9V18.4L14.7 12.6Z" fill="#DCE3EC" stroke="#07090C" stroke-width="0.9" stroke-linejoin="round"/>`
  ),
  // Understated champagne-sand tactical military delta silhouette
  aircraftMil: makeIcon(
    `<path d="M16 3.2L17.7 11.8L27.8 19.8V21.2L17.5 17.5L17.2 24.2L20.9 26.9V28.2L16 26.7L11.1 28.2V26.9L14.8 24.2L14.5 17.5L4.2 21.2V19.8L14.3 11.8Z" fill="#C9B38C" stroke="#07090C" stroke-width="0.95" stroke-linejoin="round"/><line x1="16" y1="6.8" x2="16" y2="11.6" stroke="#07090C" stroke-width="0.75"/>`
  ),
  // Wide-span tanker / ISR silhouette with fine wing pod markers
  aircraftTanker: makeIcon(
    `<path d="M16 3.4L17.5 12L28.8 17.2V18.5L17.4 15.6L17.2 23.6L21.2 26.4V27.7L16 26.3L10.8 27.7V26.4L14.8 23.6L14.6 15.6L3.2 18.5V17.2L14.5 12Z" fill="#C9B38C" stroke="#07090C" stroke-width="0.9" stroke-linejoin="round"/><line x1="10.2" y1="13.8" x2="10.2" y2="17" stroke="#E6EAF0" stroke-width="0.7"/><line x1="21.8" y1="13.8" x2="21.8" y2="17" stroke="#E6EAF0" stroke-width="0.7"/><line x1="16" y1="26.3" x2="16" y2="29.6" stroke="#E6EAF0" stroke-width="0.8"/>`
  ),
  // Emergency squawk aircraft: crimson jet inside razor-thin ring
  aircraftAlert: makeIcon(
    `<circle cx="16" cy="16" r="13.2" stroke="#D13D45" stroke-width="0.95" stroke-opacity="0.9"/><path d="M16 5.8L17.2 13L25.4 17.6V19L17 16.2L16.8 22.6L19.6 24.7V25.9L16 24.7L12.4 25.9V24.7L15.2 22.6L15 16.2L6.6 19V17.6L14.8 13Z" fill="#D13D45" stroke="#E6EAF0" stroke-width="0.65" stroke-linejoin="round"/>`
  ),
  // Tiny sharp cool-steel marine directional chevron (no bulky white dot)
  vessel: makeIcon(
    `<path d="M16 4.8L21 15.2L18.8 26.8H13.2L11 15.2Z" fill="#8EA2B8" stroke="#07090C" stroke-width="1.05" stroke-linejoin="round"/><line x1="16" y1="7.2" x2="16" y2="23.5" stroke="#E6EAF0" stroke-width="0.75" stroke-opacity="0.55"/>`
  ),
  // OFAC sanctioned vessel: crisp crimson chevron + delicate concentric hairline reticle
  vesselSanctioned: makeIcon(
    `<circle cx="16" cy="16" r="13.4" stroke="#D13D45" stroke-width="0.95"/><circle cx="16" cy="16" r="10.2" stroke="#D13D45" stroke-width="0.55" stroke-opacity="0.55"/><path d="M16 6.8L20 15L18.3 24.8H13.7L12 15Z" fill="#D13D45" stroke="#E6EAF0" stroke-width="0.65" stroke-linejoin="round"/>`
  ),
  // Clean geometric CAD micro-satellites with fine solar-array lines
  satellite: makeIcon(
    `<rect x="13.6" y="13.6" width="4.8" height="4.8" fill="#E6EAF0" stroke="#07090C" stroke-width="0.8"/><rect x="3" y="13.9" width="9" height="4.2" fill="#0C0F14" fill-opacity="0.9" stroke="#8EA2B8" stroke-width="0.85"/><rect x="20" y="13.9" width="9" height="4.2" fill="#0C0F14" fill-opacity="0.9" stroke="#8EA2B8" stroke-width="0.85"/><line x1="6" y1="13.9" x2="6" y2="18.1" stroke="#8EA2B8" stroke-width="0.55"/><line x1="9" y1="13.9" x2="9" y2="18.1" stroke="#8EA2B8" stroke-width="0.55"/><line x1="23" y1="13.9" x2="23" y2="18.1" stroke="#8EA2B8" stroke-width="0.55"/><line x1="26" y1="13.9" x2="26" y2="18.1" stroke="#8EA2B8" stroke-width="0.55"/><line x1="16" y1="18.4" x2="16" y2="23.2" stroke="#E6EAF0" stroke-width="0.75"/><circle cx="16" cy="24.2" r="0.9" fill="#E6EAF0"/>`
  ),
  satelliteSar: makeIcon(
    `<rect x="13.8" y="13.8" width="4.4" height="4.4" fill="#E6EAF0" stroke="#07090C" stroke-width="0.8"/><rect x="3.2" y="14.4" width="8.8" height="3.2" fill="#0C0F14" fill-opacity="0.9" stroke="#E6EAF0" stroke-width="0.75"/><rect x="20" y="14.4" width="8.8" height="3.2" fill="#0C0F14" fill-opacity="0.9" stroke="#E6EAF0" stroke-width="0.75"/><line x1="11.2" y1="21.2" x2="20.8" y2="21.2" stroke="#E6EAF0" stroke-width="1"/><line x1="16" y1="18.2" x2="16" y2="21.2" stroke="#8EA2B8" stroke-width="0.75"/>`
  ),
  satelliteIss: makeIcon(
    `<line x1="3.2" y1="16" x2="28.8" y2="16" stroke="#E6EAF0" stroke-width="1.1"/><rect x="4.5" y="9.5" width="2.2" height="13" fill="#0C0F14" stroke="#8EA2B8" stroke-width="0.75"/><rect x="8.3" y="9.5" width="2.2" height="13" fill="#0C0F14" stroke="#8EA2B8" stroke-width="0.75"/><rect x="21.5" y="9.5" width="2.2" height="13" fill="#0C0F14" stroke="#8EA2B8" stroke-width="0.75"/><rect x="25.3" y="9.5" width="2.2" height="13" fill="#0C0F14" stroke="#8EA2B8" stroke-width="0.75"/><rect x="14.2" y="12.8" width="3.6" height="6.4" fill="#E6EAF0" stroke="#07090C" stroke-width="0.75"/>`
  ),
  // Ultra-fine flat precision crosshair reticles
  reticleCritical: makeIcon(
    `<circle cx="16" cy="16" r="10.2" stroke="#D13D45" stroke-width="0.95"/><line x1="16" y1="3" x2="16" y2="8.8" stroke="#D13D45" stroke-width="0.95"/><line x1="16" y1="23.2" x2="16" y2="29" stroke="#D13D45" stroke-width="0.95"/><line x1="3" y1="16" x2="8.8" y2="16" stroke="#D13D45" stroke-width="0.95"/><line x1="23.2" y1="16" x2="29" y2="16" stroke="#D13D45" stroke-width="0.95"/><circle cx="16" cy="16" r="2.2" fill="#D13D45" stroke="#E6EAF0" stroke-width="0.6"/>`
  ),
  reticleWatch: makeIcon(
    `<circle cx="16" cy="16" r="9.6" stroke="#C9B38C" stroke-width="0.9" stroke-opacity="0.9"/><line x1="16" y1="3.5" x2="16" y2="8.8" stroke="#C9B38C" stroke-width="0.85"/><line x1="16" y1="23.2" x2="16" y2="28.5" stroke="#C9B38C" stroke-width="0.85"/><line x1="3.5" y1="16" x2="8.8" y2="16" stroke="#C9B38C" stroke-width="0.85"/><line x1="23.2" y1="16" x2="28.5" y2="16" stroke="#C9B38C" stroke-width="0.85"/><circle cx="16" cy="16" r="1.9" fill="#C9B38C"/>`
  ),
  sarTarget: makeIcon(
    `<path d="M8 11.5V8H11.5M20.5 8H24V11.5M24 20.5V24H20.5M11.5 24H8V20.5" stroke="#E6EAF0" stroke-width="1.05"/><circle cx="16" cy="16" r="1.8" fill="#E6EAF0"/>`
  ),
  windArrow: makeIcon(
    `<path d="M16 6.5L19.4 19.5L16 17L12.6 19.5Z" stroke="#64748B" stroke-width="1" fill="none" stroke-linejoin="round"/>`
  ),
  // Subtle translucent #0C0F14 micro-markers (1px #64748B border + crisp #DCE3EC glyph)
  port: makeIcon(
    `<circle cx="16" cy="16" r="9.2" fill="#0C0F14" fill-opacity="0.88" stroke="#64748B" stroke-width="0.95"/><path d="M16 11.2v9M13.5 13.4h5M12 17.2c0 2.2 1.7 3.4 4 3.4s4-1.2 4-3.4" stroke="#DCE3EC" stroke-width="1.15" stroke-linecap="round"/>`
  ),
  airport: makeIcon(
    `<circle cx="16" cy="16" r="9.2" fill="#0C0F14" fill-opacity="0.88" stroke="#64748B" stroke-width="0.95"/><path d="M16 10.2L17 14.2L21 16.4V17.5L16.9 16.4L16.7 19.8L18.4 21V21.8L16 21.1L13.6 21.8V21L15.3 19.8L15.1 16.4L11 17.5V16.4L15 14.2Z" fill="#DCE3EC"/>`
  ),
  power_plant: makeIcon(
    `<circle cx="16" cy="16" r="9.2" fill="#0C0F14" fill-opacity="0.88" stroke="#64748B" stroke-width="0.95"/><path d="M17 10.4L12.2 16.6H15.8L15 21.6L19.8 15.4H16.2Z" stroke="#DCE3EC" stroke-width="1.05" stroke-linejoin="round"/>`
  ),
  substation: makeIcon(
    `<circle cx="16" cy="16" r="7.4" fill="#0C0F14" fill-opacity="0.88" stroke="#64748B" stroke-width="0.9"/><circle cx="16" cy="16" r="2" fill="#DCE3EC"/>`
  ),
  refinery: makeIcon(
    `<circle cx="16" cy="16" r="9.2" fill="#0C0F14" fill-opacity="0.88" stroke="#64748B" stroke-width="0.95"/><path d="M16 11C16 11 19.6 14.8 19.6 17.4a3.6 3.6 0 0 1-7.2 0c0-2.6 3.6-6.4 3.6-6.4Z" stroke="#DCE3EC" stroke-width="1.1"/>`
  ),
  chokepoint: makeIcon(
    `<path d="M16 6.8L25.2 16L16 25.2L6.8 16Z" fill="#0C0F14" fill-opacity="0.9" stroke="#DCE3EC" stroke-width="0.95"/><circle cx="16" cy="16" r="1.8" fill="#DCE3EC"/>`
  ),
  landing_point: makeIcon(
    `<circle cx="16" cy="16" r="5.8" fill="#0C0F14" fill-opacity="0.88" stroke="#64748B" stroke-width="0.9"/><circle cx="16" cy="16" r="1.5" fill="#DCE3EC"/>`
  ),
  sdr_receiver: makeIcon(
    `<circle cx="16" cy="16" r="7.8" fill="#0C0F14" fill-opacity="0.88" stroke="#64748B" stroke-width="0.9"/><path d="M12.2 17.6a4.8 4.8 0 0 1 7.6 0" stroke="#DCE3EC" stroke-width="1.05" stroke-linecap="round"/><circle cx="16" cy="19.1" r="1.2" fill="#DCE3EC"/>`
  ),
  camera: makeIcon(
    `<circle cx="16" cy="16" r="8.2" fill="#0C0F14" fill-opacity="0.88" stroke="#64748B" stroke-width="0.9"/><rect x="11.2" y="13" width="6.8" height="6" rx="1" stroke="#DCE3EC" stroke-width="0.95"/><polygon points="18.2,14.5 21.4,13 21.4,19 18.2,17.5" stroke="#DCE3EC" stroke-width="0.9" fill="none" stroke-linejoin="round"/>`
  ),
  // Minimal geometric micro-dots & thin diamonds (zero clunky orange icons)
  earthquake: makeIcon(
    `<circle cx="16" cy="16" r="9.8" stroke="#C9B38C" stroke-width="0.75" stroke-opacity="0.75"/><circle cx="16" cy="16" r="5.4" stroke="#C9B38C" stroke-width="0.75" stroke-opacity="0.9"/><circle cx="16" cy="16" r="1.8" fill="#DCE3EC"/>`
  ),
  thermal: makeIcon(
    `<circle cx="16" cy="16" r="5.6" fill="#0C0F14" fill-opacity="0.85" stroke="#C9B38C" stroke-width="0.9"/><circle cx="16" cy="16" r="2" fill="#C9B38C"/>`
  ),
  news: makeIcon(
    `<path d="M16 9.5L22.5 16L16 22.5L9.5 16Z" fill="#0C0F14" fill-opacity="0.85" stroke="#94A3B8" stroke-width="0.9"/><circle cx="16" cy="16" r="1.4" fill="#C9B38C"/>`
  ),
  disaster: makeIcon(
    `<path d="M16 9.2L22.8 21.2H9.2Z" fill="#0C0F14" fill-opacity="0.88" stroke="#C9B38C" stroke-width="0.95" stroke-linejoin="round"/><circle cx="16" cy="17.8" r="1.1" fill="#DCE3EC"/>`
  ),
  cyberAlert: makeIcon(
    `<path d="M16 8.8L23 21H9Z" fill="#0C0F14" fill-opacity="0.88" stroke="#C9B38C" stroke-width="0.95" stroke-linejoin="round"/><line x1="16" y1="13.2" x2="16" y2="16.8" stroke="#DCE3EC" stroke-width="1.1" stroke-linecap="round"/><circle cx="16" cy="19" r="0.9" fill="#DCE3EC"/>`
  ),
  radiation: makeIcon(
    `<circle cx="16" cy="16" r="6.4" fill="#0C0F14" fill-opacity="0.88" stroke="#C9B38C" stroke-width="0.9"/><circle cx="16" cy="16" r="1.9" fill="#C9B38C"/>`
  ),
} as const;

const TANKER_ISR_PREFIXES = [
  "KC10", "KC135", "K35", "KC46", "A332", "KC30",
  "E3", "RC135", "R135", "P8", "P3", "HC13", "RQ4", "MQ9", "E6", "E8",
];

export function isTankerOrIsr(aircraftType: string | null | undefined): boolean {
  if (!aircraftType) return false;
  const up = aircraftType.toUpperCase();
  return TANKER_ISR_PREFIXES.some((p) => up.startsWith(p));
}

export function getSatelliteIcon(name: string, constellation: string): IconSpec {
  const up = name.toUpperCase();
  if (up.includes("ISS") || constellation === "station") return ICONS.satelliteIss;
  if (constellation === "sar" || up.includes("SENTINEL-1")) return ICONS.satelliteSar;
  return ICONS.satellite;
}

export function getEntityIcon(entityType: string): IconSpec {
  switch (entityType) {
    case "port":
      return ICONS.port;
    case "airport":
      return ICONS.airport;
    case "power_plant":
      return ICONS.power_plant;
    case "substation":
      return ICONS.substation;
    case "refinery":
      return ICONS.refinery;
    case "chokepoint":
      return ICONS.chokepoint;
    case "landing_point":
      return ICONS.landing_point;
    case "sdr_receiver":
      return ICONS.sdr_receiver;
    case "camera":
      return ICONS.camera;
    default:
      return ICONS.port;
  }
}

export function getEventIcon(sourceId: string, eventType: string): IconSpec {
  if (sourceId === "usgs_eq" || sourceId === "ign_eq") return ICONS.earthquake;
  if (sourceId === "nasa_firms") return ICONS.thermal;
  if (sourceId === "safecast") return ICONS.radiation;
  if (sourceId === "gdacs" || sourceId === "nasa_eonet") return ICONS.disaster;
  if (eventType === "cyber_outage" || eventType === "internet_outage") return ICONS.cyberAlert;
  return ICONS.news;
}
