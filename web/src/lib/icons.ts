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

function makeIcon(svgBody: string, size = 32): IconSpec {
  const half = size / 2;
  return {
    url: svgUrl(
      `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 32 32">${svgBody}</svg>`
    ),
    width: size,
    height: size,
    anchorX: half,
    anchorY: half,
    mask: false,
  };
}

export const ICONS = {
  aircraftCivil: makeIcon(
    `<path d="M16 2 L20 13 L30 18 L30 21 L20 18 L19 26 L23 28 L23 30 L16 28.5 L9 30 L9 28 L13 26 L12 18 L2 21 L2 18 L12 13 Z" fill="#10b981" stroke="#03140d" stroke-width="1.8" stroke-linejoin="round"/>`
  ),
  aircraftMil: makeIcon(
    `<path d="M16 2 L20 12 L29 19 L29 22 L20 19 L19 25 L23 28 L23 30 L16 28.2 L9 30 L9 28 L13 25 L12 19 L3 22 L3 19 L12 12 Z" fill="#fb923c" stroke="#1b0903" stroke-width="1.8" stroke-linejoin="round"/>`
  ),
  aircraftAlert: makeIcon(
    `<path d="M16 2 L20 13 L30 18 L30 21 L20 18 L19 26 L23 28 L23 30 L16 28.5 L9 30 L9 28 L13 26 L12 18 L2 21 L2 18 L12 13 Z" fill="#f43f5e" stroke="#fff" stroke-width="1.8" stroke-linejoin="round"/>`
  ),
  vessel: makeIcon(
    `<path d="M16 3 L23 13 L21 28 L11 28 L9 13 Z" fill="#38bdf8" stroke="#04101a" stroke-width="2" stroke-linejoin="round"/><circle cx="16" cy="18" r="2.2" fill="#e0f2fe"/>`
  ),
  vesselSanctioned: makeIcon(
    `<circle cx="16" cy="16" r="14" fill="rgba(244,63,94,0.22)" stroke="#fb7185" stroke-width="1.8" stroke-dasharray="3 2"/><path d="M16 5 L22 14 L20.5 26 L11.5 26 L10 14 Z" fill="#f43f5e" stroke="#fff" stroke-width="1.8" stroke-linejoin="round"/><circle cx="16" cy="18" r="2.1" fill="#fff"/>`
  ),
  satellite: makeIcon(
    `<rect x="12" y="12" width="8" height="8" rx="1" fill="#e0f2fe" stroke="#020617" stroke-width="1.6"/><rect x="2" y="13" width="9" height="6" rx="1" fill="#c084fc" stroke="#020617" stroke-width="1.2"/><rect x="21" y="13" width="9" height="6" rx="1" fill="#c084fc" stroke="#020617" stroke-width="1.2"/><line x1="16" y1="20" x2="16" y2="27" stroke="#e0f2fe" stroke-width="2"/><circle cx="16" cy="27" r="2" fill="#c084fc"/>`
  ),
  sarTarget: makeIcon(
    `<rect x="6" y="6" width="20" height="20" rx="3" fill="rgba(244,114,182,0.2)" stroke="#f472b6" stroke-width="2"/><circle cx="16" cy="16" r="3.8" fill="#f472b6" stroke="#fff" stroke-width="1.2"/>`
  ),
  cyberAlert: makeIcon(
    `<polygon points="16,3 29,26 3,26" fill="rgba(167,139,250,0.24)" stroke="#a78bfa" stroke-width="2"/><rect x="14.6" y="11" width="2.8" height="8" rx="1" fill="#f3e8ff"/><circle cx="16" cy="22.2" r="1.7" fill="#f3e8ff"/>`
  ),
  windArrow: makeIcon(
    `<path d="M16 4 L22 22 L16 18 L10 22 Z" fill="#67e8f9" stroke="#04121d" stroke-width="1.4" stroke-linejoin="round"/>`
  ),
  port: makeIcon(
    `<circle cx="16" cy="16" r="12.5" fill="rgba(6,16,28,0.9)" stroke="#38bdf8" stroke-width="1.9"/><path d="M16 7.5 v13 M12 11.5 h8 M9.5 18 c0 3.8 2.8 5.5 6.5 5.5 s6.5-1.7 6.5-5.5" fill="none" stroke="#7dd3fc" stroke-width="2.2" stroke-linecap="round"/><circle cx="16" cy="7.5" r="1.9" fill="#38bdf8"/>`
  ),
  airport: makeIcon(
    `<circle cx="16" cy="16" r="12.5" fill="rgba(8,14,28,0.9)" stroke="#a78bfa" stroke-width="1.9"/><path d="M16 7.5 L18.2 14 L24 17 L24 19 L18.2 17.5 L17.8 22.5 L20 24 L20 25.2 L16 24.2 L12 25.2 L12 24 L14.2 22.5 L13.8 17.5 L8 19 L8 17 L13.8 14 Z" fill="#c4b5fd"/>`
  ),
  power_plant: makeIcon(
    `<circle cx="16" cy="16" r="12" fill="rgba(20,15,6,0.9)" stroke="#fbbf24" stroke-width="1.9"/><path d="M17.5 6.5 L10 17 h5.5 L14 25.5 L22 14.5 h-5.5 Z" fill="#fde047"/>`
  ),
  substation: makeIcon(
    `<circle cx="16" cy="16" r="10" fill="rgba(20,15,6,0.88)" stroke="#fcd34d" stroke-width="1.8"/><circle cx="16" cy="16" r="3.4" fill="#fde047"/>`
  ),
  refinery: makeIcon(
    `<circle cx="16" cy="16" r="12" fill="rgba(24,11,5,0.9)" stroke="#f97316" stroke-width="1.9"/><path d="M16 6.8 C16 6.8 22.5 14.2 22.5 18.8 a6.5 6.5 0 0 1 -13 0 c0 -4.6 6.5 -12 6.5 -12 Z" fill="#fb923c"/>`
  ),
  chokepoint: makeIcon(
    `<path d="M16 3.5 L28.5 16 L16 28.5 L3.5 16 Z" fill="rgba(6,24,36,0.9)" stroke="#22d3ee" stroke-width="2.2"/><circle cx="16" cy="16" r="3" fill="#ecfeff"/>`
  ),
  landing_point: makeIcon(
    `<circle cx="16" cy="16" r="9.5" fill="rgba(4,20,30,0.88)" stroke="#22d3ee" stroke-width="1.9"/><circle cx="16" cy="16" r="3.2" fill="#67e8f9"/>`
  ),
  sdr_receiver: makeIcon(
    `<circle cx="16" cy="16" r="11" fill="rgba(18,12,30,0.9)" stroke="#c084fc" stroke-width="1.8"/><path d="M10 20 a8 8 0 0 1 12 0 M12.5 17.5 a5 5 0 0 1 7 0" fill="none" stroke="#e9d5ff" stroke-width="1.8" stroke-linecap="round"/><circle cx="16" cy="21" r="2" fill="#c084fc"/>`
  ),
  camera: makeIcon(
    `<rect x="6" y="10" width="16" height="12" rx="2.5" fill="rgba(6,18,28,0.92)" stroke="#38bdf8" stroke-width="1.8"/><polygon points="22,13 28,9.5 28,22.5 22,19" fill="#38bdf8"/>`
  ),
  earthquake: makeIcon(
    `<circle cx="16" cy="16" r="13.5" fill="rgba(244,63,94,0.2)" stroke="#fb7185" stroke-width="1.8"/><circle cx="16" cy="16" r="8.5" fill="rgba(244,63,94,0.34)" stroke="#fda4af" stroke-width="1.6"/><circle cx="16" cy="16" r="3.8" fill="#f43f5e" stroke="#fff" stroke-width="1.1"/>`
  ),
  thermal: makeIcon(
    `<circle cx="16" cy="16" r="12.5" fill="rgba(30,10,5,0.9)" stroke="#f97316" stroke-width="1.9"/><path d="M16 6.5 c2.8 3.8 5.8 6.2 5.8 10.5 a5.8 5.8 0 0 1 -11.6 0 c0-2.4 1.2-4.4 2.8-6.2 0 1.9 1 2.9 1.9 2.9 0-3 1-4.8 1.1-7.2 Z" fill="#fb923c"/>`
  ),
  news: makeIcon(
    `<path d="M16 3.5 L28 16 L16 28.5 L4 16 Z" fill="rgba(36,24,4,0.92)" stroke="#fbbf24" stroke-width="2"/><rect x="14.6" y="10" width="2.8" height="8" rx="1" fill="#fef08a"/><circle cx="16" cy="21.5" r="1.7" fill="#fef08a"/>`
  ),
  disaster: makeIcon(
    `<circle cx="16" cy="16" r="12" fill="rgba(38,18,6,0.9)" stroke="#fb923c" stroke-width="1.9"/><path d="M16 8 L23 22 H9 Z" fill="none" stroke="#fdba74" stroke-width="2" stroke-linejoin="round"/><circle cx="16" cy="18.5" r="1.5" fill="#fff"/>`
  ),
  radiation: makeIcon(
    `<circle cx="16" cy="16" r="11.5" fill="rgba(26,24,4,0.9)" stroke="#eab308" stroke-width="1.8"/><circle cx="16" cy="16" r="3" fill="#facc15"/><path d="M16 8 a8 8 0 0 1 6.9 4 l-4 2.3 M16 8 a8 8 0 0 0 -6.9 4 l4 2.3 M12 22.8 a8 8 0 0 0 8 0" fill="none" stroke="#facc15" stroke-width="2" stroke-linecap="round"/>`
  ),
} as const;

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
