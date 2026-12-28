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

/* Desaturated Institutional Tactical Icons — No Neon, No Purple */
export const ICONS = {
  aircraftCivil: makeIcon(
    `<path d="M16 2 L20 13 L30 18 L30 21 L20 18 L19 26 L23 28 L23 30 L16 28.5 L9 30 L9 28 L13 26 L12 18 L2 21 L2 18 L12 13 Z" fill="#9aa3ae" stroke="#090b0e" stroke-width="1.8" stroke-linejoin="round"/>`
  ),
  aircraftMil: makeIcon(
    `<path d="M16 2 L20 12 L29 19 L29 22 L20 19 L19 25 L23 28 L23 30 L16 28.2 L9 30 L9 28 L13 25 L12 19 L3 22 L3 19 L12 12 Z" fill="#c78a2e" stroke="#090b0e" stroke-width="1.8" stroke-linejoin="round"/>`
  ),
  aircraftAlert: makeIcon(
    `<path d="M16 2 L20 13 L30 18 L30 21 L20 18 L19 26 L23 28 L23 30 L16 28.5 L9 30 L9 28 L13 26 L12 18 L2 21 L2 18 L12 13 Z" fill="#c93b43" stroke="#e4e7eb" stroke-width="1.6" stroke-linejoin="round"/>`
  ),
  vessel: makeIcon(
    `<path d="M16 3 L23 13 L21 28 L11 28 L9 13 Z" fill="#4f8a94" stroke="#090b0e" stroke-width="2" stroke-linejoin="round"/><circle cx="16" cy="18" r="2" fill="#e4e7eb"/>`
  ),
  vesselSanctioned: makeIcon(
    `<circle cx="16" cy="16" r="13.5" fill="rgba(201,59,67,0.2)" stroke="#c93b43" stroke-width="1.8"/><path d="M16 5 L22 14 L20.5 26 L11.5 26 L10 14 Z" fill="#c93b43" stroke="#e4e7eb" stroke-width="1.6" stroke-linejoin="round"/><circle cx="16" cy="18" r="1.9" fill="#e4e7eb"/>`
  ),
  satellite: makeIcon(
    `<rect x="12" y="12" width="8" height="8" fill="#e4e7eb" stroke="#090b0e" stroke-width="1.5"/><rect x="3" y="13" width="8" height="6" fill="#9aa3ae" stroke="#090b0e" stroke-width="1.2"/><rect x="21" y="13" width="8" height="6" fill="#9aa3ae" stroke="#090b0e" stroke-width="1.2"/><line x1="16" y1="20" x2="16" y2="26" stroke="#b8c0ca" stroke-width="1.6"/>`
  ),
  sarTarget: makeIcon(
    `<rect x="6" y="6" width="20" height="20" fill="rgba(228,231,235,0.14)" stroke="#b8c0ca" stroke-width="1.8"/><circle cx="16" cy="16" r="3.4" fill="#e4e7eb"/>`
  ),
  cyberAlert: makeIcon(
    `<polygon points="16,4 28,25 4,25" fill="rgba(199,138,46,0.22)" stroke="#c78a2e" stroke-width="1.8"/><rect x="14.7" y="11" width="2.6" height="7.5" fill="#e4e7eb"/><circle cx="16" cy="21.5" r="1.5" fill="#e4e7eb"/>`
  ),
  windArrow: makeIcon(
    `<path d="M16 5 L21 21 L16 17.5 L11 21 Z" fill="#7a838f" stroke="#090b0e" stroke-width="1.3" stroke-linejoin="round"/>`
  ),
  port: makeIcon(
    `<rect x="5" y="5" width="22" height="22" fill="rgba(15,18,22,0.92)" stroke="#4f8a94" stroke-width="1.6"/><path d="M16 9 v12 M12.5 12.5 h7 M10.5 17.5 c0 3.2 2.4 4.8 5.5 4.8 s5.5-1.6 5.5-4.8" fill="none" stroke="#9ac0c7" stroke-width="2" stroke-linecap="round"/>`
  ),
  airport: makeIcon(
    `<rect x="5" y="5" width="22" height="22" fill="rgba(15,18,22,0.92)" stroke="#6b7280" stroke-width="1.6"/><path d="M16 8.5 L18 14 L23 16.5 L23 18.2 L18 17 L17.6 21.5 L19.5 23 L19.5 24 L16 23.2 L12.5 24 L12.5 23 L14.4 21.5 L14 17 L9 18.2 L9 16.5 L14 14 Z" fill="#b8c0ca"/>`
  ),
  power_plant: makeIcon(
    `<rect x="5" y="5" width="22" height="22" fill="rgba(15,18,22,0.92)" stroke="#b3743a" stroke-width="1.6"/><path d="M17.5 8 L11 17 h5 L14.5 24 L21 15 h-5 Z" fill="#c78a2e"/>`
  ),
  substation: makeIcon(
    `<rect x="7" y="7" width="18" height="18" fill="rgba(15,18,22,0.92)" stroke="#b3743a" stroke-width="1.5"/><circle cx="16" cy="16" r="3" fill="#c78a2e"/>`
  ),
  refinery: makeIcon(
    `<rect x="5" y="5" width="22" height="22" fill="rgba(15,18,22,0.92)" stroke="#b3743a" stroke-width="1.6"/><path d="M16 8.5 C16 8.5 21.5 14.8 21.5 18.5 a5.5 5.5 0 0 1 -11 0 c0 -3.7 5.5 -10 5.5 -10 Z" fill="#b3743a"/>`
  ),
  chokepoint: makeIcon(
    `<path d="M16 4 L28 16 L16 28 L4 16 Z" fill="rgba(15,18,22,0.92)" stroke="#4f8a94" stroke-width="1.9"/><circle cx="16" cy="16" r="2.8" fill="#e4e7eb"/>`
  ),
  landing_point: makeIcon(
    `<circle cx="16" cy="16" r="8" fill="rgba(15,18,22,0.92)" stroke="#4f8a94" stroke-width="1.6"/><circle cx="16" cy="16" r="2.6" fill="#7ab0b9"/>`
  ),
  sdr_receiver: makeIcon(
    `<rect x="7" y="7" width="18" height="18" fill="rgba(15,18,22,0.92)" stroke="#6b7280" stroke-width="1.5"/><path d="M11 19 a6.5 6.5 0 0 1 10 0" fill="none" stroke="#b8c0ca" stroke-width="1.6"/><circle cx="16" cy="20" r="1.8" fill="#b8c0ca"/>`
  ),
  camera: makeIcon(
    `<rect x="6" y="10" width="15" height="12" fill="rgba(15,18,22,0.92)" stroke="#6b7280" stroke-width="1.5"/><polygon points="21,13 27,10 27,22 21,19" fill="#9aa3ae"/>`
  ),
  earthquake: makeIcon(
    `<circle cx="16" cy="16" r="12" fill="rgba(201,59,67,0.16)" stroke="#c93b43" stroke-width="1.6"/><circle cx="16" cy="16" r="6.8" fill="rgba(201,59,67,0.28)" stroke="#c93b43" stroke-width="1.4"/><circle cx="16" cy="16" r="3" fill="#e4e7eb"/>`
  ),
  thermal: makeIcon(
    `<circle cx="16" cy="16" r="11" fill="rgba(179,116,58,0.22)" stroke="#b3743a" stroke-width="1.6"/><circle cx="16" cy="16" r="4" fill="#c78a2e"/>`
  ),
  news: makeIcon(
    `<path d="M16 4.5 L27 16 L16 27.5 L5 16 Z" fill="rgba(15,18,22,0.92)" stroke="#c78a2e" stroke-width="1.7"/><rect x="14.7" y="10.5" width="2.6" height="7" fill="#e4e7eb"/><circle cx="16" cy="20.8" r="1.5" fill="#e4e7eb"/>`
  ),
  disaster: makeIcon(
    `<circle cx="16" cy="16" r="11" fill="rgba(15,18,22,0.92)" stroke="#b3743a" stroke-width="1.6"/><path d="M16 9.5 L22 21 H10 Z" fill="none" stroke="#c78a2e" stroke-width="1.7" stroke-linejoin="round"/>`
  ),
  radiation: makeIcon(
    `<circle cx="16" cy="16" r="10.5" fill="rgba(15,18,22,0.92)" stroke="#c78a2e" stroke-width="1.5"/><circle cx="16" cy="16" r="2.8" fill="#c78a2e"/>`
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
