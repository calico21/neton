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

function makeIcon(svgBody: string, size = 40): IconSpec {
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
 * Precision 3-Tone CAD Tactical Iconography
 * - Bone / Cool Steel: #E6EAF0 / #7C8798 (normal air, AIS, satellites, infra, grid)
 * - Muted Crimson:     #C93B43 (CRITICAL / OFAC / L4_CONFIRMED / emergency squawk)
 * - Desaturated Amber: #C78A2E (L2_ELEVATED / L3_HIGH / MIL / GPSJam watch states)
 */
export const ICONS = {
  // Sleek swept-wing civil aircraft silhouette
  aircraftCivil: makeIcon(
    `<path d="M16 3.5L17.6 12.2L28.5 18.2L28.5 20.1L17.4 16.5L17.1 24.4L20.8 27.1L20.8 28.6L16 27.1L11.2 28.6L11.2 27.1L14.9 24.4L14.6 16.5L3.5 20.1L3.5 18.2L14.4 12.2Z" fill="#C8D0DC" stroke="#090B0E" stroke-width="1.15" stroke-linejoin="round"/>`
  ),
  // Crisp tactical military silhouette (amber watch tone)
  aircraftMil: makeIcon(
    `<path d="M16 3L18 11.4L28.5 19.6L28.5 21.5L17.8 17.6L17.5 24.5L21.5 27.4L21.5 29L16 27.2L10.5 29L10.5 27.4L14.5 24.5L14.2 17.6L3.5 21.5L3.5 19.6L14 11.4Z" fill="#C78A2E" stroke="#090B0E" stroke-width="1.2" stroke-linejoin="round"/><line x1="16" y1="6.5" x2="16" y2="12" stroke="#090B0E" stroke-width="0.9"/>`
  ),
  // Distinct wide-span tanker / ISR silhouette with pod marks
  aircraftTanker: makeIcon(
    `<path d="M16 3.2L17.9 11.8L29.5 17.2L29.5 18.9L17.7 15.8L17.4 23.8L21.6 26.8L21.6 28.4L16 26.8L10.4 28.4L10.4 26.8L14.6 23.8L14.3 15.8L2.5 18.9L2.5 17.2L14.1 11.8Z" fill="#C78A2E" stroke="#090B0E" stroke-width="1.15" stroke-linejoin="round"/><line x1="10" y1="13.5" x2="10" y2="17.5" stroke="#E6EAF0" stroke-width="0.9"/><line x1="22" y1="13.5" x2="22" y2="17.5" stroke="#E6EAF0" stroke-width="0.9"/><line x1="16" y1="26.8" x2="16" y2="30.5" stroke="#E6EAF0" stroke-width="1"/>`
  ),
  // Emergency squawk aircraft (crimson + precision outer reticle)
  aircraftAlert: makeIcon(
    `<circle cx="16" cy="16" r="13.8" stroke="#C93B43" stroke-width="1.15"/><path d="M16 5.5L17.5 13L26 17.8L26 19.4L17.3 16.4L17 22.8L20 25L20 26.3L16 25L12 26.3L12 25L15 22.8L14.7 16.4L6 19.4L6 17.8L14.5 13Z" fill="#C93B43" stroke="#E6EAF0" stroke-width="0.95" stroke-linejoin="round"/>`
  ),
  // Sleek geometric marine chevron / hull (cool steel)
  vessel: makeIcon(
    `<path d="M16 4L21.5 13.8L19.6 27.5H12.4L10.5 13.8Z" fill="#7C8798" stroke="#090B0E" stroke-width="1.3" stroke-linejoin="round"/><line x1="16" y1="6.5" x2="16" y2="24" stroke="#E6EAF0" stroke-width="0.8" opacity="0.65"/>`
  ),
  // OFAC sanctioned vessel: sleek crimson hull + delicate 1px outer ring (no giant blob)
  vesselSanctioned: makeIcon(
    `<circle cx="16" cy="16" r="13.5" stroke="#C93B43" stroke-width="1.25"/><line x1="16" y1="0.8" x2="16" y2="3.5" stroke="#C93B43" stroke-width="1.1"/><line x1="16" y1="28.5" x2="16" y2="31.2" stroke="#C93B43" stroke-width="1.1"/><line x1="0.8" y1="16" x2="3.5" y2="16" stroke="#C93B43" stroke-width="1.1"/><line x1="28.5" y1="16" x2="31.2" y2="16" stroke="#C93B43" stroke-width="1.1"/><path d="M16 6.5L20.5 14.5L18.9 25.5H13.1L11.5 14.5Z" fill="#C93B43" stroke="#E6EAF0" stroke-width="0.9" stroke-linejoin="round"/>`
  ),
  // CAD-style micro-satellites with delicate solar-array lines
  satellite: makeIcon(
    `<rect x="13.2" y="13.2" width="5.6" height="5.6" fill="#E6EAF0" stroke="#090B0E" stroke-width="1"/><rect x="2.5" y="13.6" width="9.2" height="4.8" fill="#101318" stroke="#7C8798" stroke-width="1"/><rect x="20.3" y="13.6" width="9.2" height="4.8" fill="#101318" stroke="#7C8798" stroke-width="1"/><line x1="5.6" y1="13.6" x2="5.6" y2="18.4" stroke="#7C8798" stroke-width="0.7"/><line x1="8.7" y1="13.6" x2="8.7" y2="18.4" stroke="#7C8798" stroke-width="0.7"/><line x1="23.4" y1="13.6" x2="23.4" y2="18.4" stroke="#7C8798" stroke-width="0.7"/><line x1="26.5" y1="13.6" x2="26.5" y2="18.4" stroke="#7C8798" stroke-width="0.7"/><line x1="16" y1="18.8" x2="16" y2="23.8" stroke="#E6EAF0" stroke-width="0.9"/><circle cx="16" cy="24.8" r="1" fill="#E6EAF0"/>`
  ),
  satelliteSar: makeIcon(
    `<rect x="13.5" y="13.5" width="5" height="5" fill="#E6EAF0" stroke="#090B0E" stroke-width="1"/><rect x="3" y="14.2" width="9" height="3.6" fill="#101318" stroke="#E6EAF0" stroke-width="0.9"/><rect x="20" y="14.2" width="9" height="3.6" fill="#101318" stroke="#E6EAF0" stroke-width="0.9"/><line x1="11" y1="21.2" x2="21" y2="21.2" stroke="#E6EAF0" stroke-width="1.2"/><line x1="16" y1="18.5" x2="16" y2="21.2" stroke="#7C8798" stroke-width="0.9"/>`
  ),
  satelliteIss: makeIcon(
    `<line x1="3" y1="16" x2="29" y2="16" stroke="#E6EAF0" stroke-width="1.3"/><rect x="4" y="9" width="2.4" height="14" fill="#101318" stroke="#7C8798" stroke-width="0.9"/><rect x="8.2" y="9" width="2.4" height="14" fill="#101318" stroke="#7C8798" stroke-width="0.9"/><rect x="21.4" y="9" width="2.4" height="14" fill="#101318" stroke="#7C8798" stroke-width="0.9"/><rect x="25.6" y="9" width="2.4" height="14" fill="#101318" stroke="#7C8798" stroke-width="0.9"/><rect x="14" y="12.5" width="4" height="7" fill="#E6EAF0" stroke="#090B0E" stroke-width="0.9"/>`
  ),
  // Precision flat reticle target (critical & watch variants)
  reticleCritical: makeIcon(
    `<circle cx="16" cy="16" r="10.5" stroke="#C93B43" stroke-width="1.15"/><line x1="16" y1="2.5" x2="16" y2="8.5" stroke="#C93B43" stroke-width="1.15"/><line x1="16" y1="23.5" x2="16" y2="29.5" stroke="#C93B43" stroke-width="1.15"/><line x1="2.5" y1="16" x2="8.5" y2="16" stroke="#C93B43" stroke-width="1.15"/><line x1="23.5" y1="16" x2="29.5" y2="16" stroke="#C93B43" stroke-width="1.15"/><circle cx="16" cy="16" r="2.6" fill="#C93B43" stroke="#E6EAF0" stroke-width="0.8"/>`
  ),
  reticleWatch: makeIcon(
    `<circle cx="16" cy="16" r="10" stroke="#C78A2E" stroke-width="1.1"/><line x1="16" y1="3" x2="16" y2="8.5" stroke="#C78A2E" stroke-width="1.1"/><line x1="16" y1="23.5" x2="16" y2="29" stroke="#C78A2E" stroke-width="1.1"/><line x1="3" y1="16" x2="8.5" y2="16" stroke="#C78A2E" stroke-width="1.1"/><line x1="23.5" y1="16" x2="29" y2="16" stroke="#C78A2E" stroke-width="1.1"/><circle cx="16" cy="16" r="2.2" fill="#C78A2E"/>`
  ),
  sarTarget: makeIcon(
    `<path d="M7 11V7H11M21 7H25V11M25 21V25H21M11 25H7V21" stroke="#E6EAF0" stroke-width="1.35"/><circle cx="16" cy="16" r="2.3" fill="#E6EAF0"/>`
  ),
  cyberAlert: makeIcon(
    `<polygon points="16,5 27,24.5 5,24.5" fill="#101318" stroke="#C78A2E" stroke-width="1.3"/><line x1="16" y1="11.5" x2="16" y2="17.8" stroke="#E6EAF0" stroke-width="1.5" stroke-linecap="round"/><circle cx="16" cy="21" r="1.2" fill="#E6EAF0"/>`
  ),
  windArrow: makeIcon(
    `<path d="M16 5.5L20 20L16 17L12 20Z" stroke="#7C8798" stroke-width="1.2" fill="none" stroke-linejoin="round"/>`
  ),
  // Precision hairline infrastructure glyphs (strict bone/steel matte tiles)
  port: makeIcon(
    `<rect x="6" y="6" width="20" height="20" rx="2.5" fill="#101318" fill-opacity="0.92" stroke="#7C8798" stroke-width="1.15"/><path d="M16 10.5v10.5M13 13h6M11.2 17.5c0 2.6 2 4 4.8 4s4.8-1.4 4.8-4" stroke="#E6EAF0" stroke-width="1.3" stroke-linecap="round"/>`
  ),
  airport: makeIcon(
    `<rect x="6" y="6" width="20" height="20" rx="2.5" fill="#101318" fill-opacity="0.92" stroke="#7C8798" stroke-width="1.15"/><path d="M16 9.5L17.2 14.5L22 17V18.3L17.1 17L16.9 20.8L18.8 22.1V23L16 22.2L13.2 23V22.1L15.1 20.8L14.9 17L10 18.3V17L14.8 14.5Z" fill="#E6EAF0"/>`
  ),
  power_plant: makeIcon(
    `<rect x="6" y="6" width="20" height="20" rx="2.5" fill="#101318" fill-opacity="0.92" stroke="#7C8798" stroke-width="1.15"/><path d="M17.2 9.5L11.5 16.8H15.8L14.8 22.5L20.5 15.2H16.2Z" stroke="#E6EAF0" stroke-width="1.2" stroke-linejoin="round"/>`
  ),
  substation: makeIcon(
    `<rect x="8" y="8" width="16" height="16" rx="2" fill="#101318" fill-opacity="0.92" stroke="#7C8798" stroke-width="1.1"/><circle cx="16" cy="16" r="2.2" fill="#E6EAF0"/>`
  ),
  refinery: makeIcon(
    `<rect x="6" y="6" width="20" height="20" rx="2.5" fill="#101318" fill-opacity="0.92" stroke="#7C8798" stroke-width="1.15"/><path d="M16 10.2C16 10.2 20.5 15 20.5 18a4.5 4.5 0 0 1-9 0c0-3 4.5-7.8 4.5-7.8Z" stroke="#E6EAF0" stroke-width="1.25"/>`
  ),
  chokepoint: makeIcon(
    `<path d="M16 5.5L26.5 16L16 26.5L5.5 16Z" fill="#101318" fill-opacity="0.92" stroke="#E6EAF0" stroke-width="1.25"/><circle cx="16" cy="16" r="2.1" fill="#E6EAF0"/>`
  ),
  landing_point: makeIcon(
    `<circle cx="16" cy="16" r="7.5" fill="#101318" fill-opacity="0.9" stroke="#7C8798" stroke-width="1.1"/><circle cx="16" cy="16" r="1.8" fill="#E6EAF0"/>`
  ),
  sdr_receiver: makeIcon(
    `<rect x="7.5" y="7.5" width="17" height="17" rx="2" fill="#101318" fill-opacity="0.92" stroke="#7C8798" stroke-width="1.1"/><path d="M11.5 18.2a5.5 5.5 0 0 1 9 0" stroke="#E6EAF0" stroke-width="1.2" stroke-linecap="round"/><circle cx="16" cy="19.8" r="1.3" fill="#E6EAF0"/>`
  ),
  camera: makeIcon(
    `<rect x="6.5" y="10.5" width="14" height="11" rx="1.5" fill="#101318" fill-opacity="0.92" stroke="#7C8798" stroke-width="1.1"/><polygon points="20.5,13.5 26,11 26,21 20.5,18.5" stroke="#E6EAF0" stroke-width="1.1" fill="none" stroke-linejoin="round"/>`
  ),
  // Precision event glyphs (amber watch / crimson seismic-critical)
  earthquake: makeIcon(
    `<circle cx="16" cy="16" r="11" stroke="#C78A2E" stroke-width="1.1"/><circle cx="16" cy="16" r="5.8" stroke="#C78A2E" stroke-width="1"/><circle cx="16" cy="16" r="2.2" fill="#E6EAF0"/>`
  ),
  thermal: makeIcon(
    `<circle cx="16" cy="16" r="9.5" fill="#101318" fill-opacity="0.82" stroke="#C78A2E" stroke-width="1.15"/><circle cx="16" cy="16" r="2.8" fill="#C78A2E"/>`
  ),
  news: makeIcon(
    `<path d="M16 6.5L25.5 16L16 25.5L6.5 16Z" fill="#101318" fill-opacity="0.9" stroke="#7C8798" stroke-width="1.15"/><circle cx="16" cy="16" r="1.8" fill="#C78A2E"/>`
  ),
  disaster: makeIcon(
    `<circle cx="16" cy="16" r="10" fill="#101318" fill-opacity="0.88" stroke="#C78A2E" stroke-width="1.15"/><path d="M16 10.5L21 20H11Z" stroke="#E6EAF0" stroke-width="1.2" stroke-linejoin="round"/>`
  ),
  radiation: makeIcon(
    `<circle cx="16" cy="16" r="9.5" fill="#101318" fill-opacity="0.88" stroke="#C78A2E" stroke-width="1.15"/><circle cx="16" cy="16" r="2.4" fill="#C78A2E"/>`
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
