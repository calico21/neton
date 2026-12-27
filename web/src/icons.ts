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
  aircraftNormal: makeIcon(
    `<path d="M16 2 L20 13 L30 18 L30 21 L20 18 L19 26 L23 28 L23 30 L16 28.5 L9 30 L9 28 L13 26 L12 18 L2 21 L2 18 L12 13 Z" fill="#10b981" stroke="#04120c" stroke-width="2" stroke-linejoin="round"/>`
  ),
  aircraftAlert: makeIcon(
    `<path d="M16 2 L20 13 L30 18 L30 21 L20 18 L19 26 L23 28 L23 30 L16 28.5 L9 30 L9 28 L13 26 L12 18 L2 21 L2 18 L12 13 Z" fill="#f43f5e" stroke="#fff" stroke-width="2" stroke-linejoin="round"/>`
  ),
  vessel: makeIcon(
    `<path d="M16 3 L23 13 L21 28 L11 28 L9 13 Z" fill="#38bdf8" stroke="#04101a" stroke-width="2.2" stroke-linejoin="round"/><circle cx="16" cy="18" r="2.2" fill="#e0f2fe"/>`
  ),
  satellite: makeIcon(
    `<rect x="12" y="12" width="8" height="8" rx="1" fill="#e0f2fe" stroke="#020617" stroke-width="1.6"/><rect x="2" y="13" width="9" height="6" rx="1" fill="#38bdf8" stroke="#020617" stroke-width="1.2"/><rect x="21" y="13" width="9" height="6" rx="1" fill="#38bdf8" stroke="#020617" stroke-width="1.2"/><line x1="16" y1="20" x2="16" y2="27" stroke="#e0f2fe" stroke-width="2"/><circle cx="16" cy="27" r="2" fill="#38bdf8"/>`
  ),
  sarTarget: makeIcon(
    `<rect x="6" y="6" width="20" height="20" rx="3" fill="rgba(236,72,153,0.22)" stroke="#f472b6" stroke-width="2.2"/><circle cx="16" cy="16" r="4" fill="#f472b6" stroke="#fff" stroke-width="1.2"/>`
  ),
  cyberAlert: makeIcon(
    `<polygon points="16,3 29,26 3,26" fill="rgba(168,85,247,0.28)" stroke="#c084fc" stroke-width="2.2"/><rect x="14.6" y="11" width="2.8" height="8" rx="1" fill="#f3e8ff"/><circle cx="16" cy="22.2" r="1.7" fill="#f3e8ff"/>`
  ),
  windArrow: makeIcon(
    `<path d="M16 4 L22 22 L16 18 L10 22 Z" fill="#67e8f9" stroke="#04121d" stroke-width="1.6" stroke-linejoin="round"/>`
  ),
  port: makeIcon(
    `<circle cx="16" cy="16" r="13" fill="rgba(6,16,28,0.88)" stroke="#38bdf8" stroke-width="2"/><path d="M16 7 v14 M12 11 h8 M9 18 c0 4 3 6 7 6 s7-2 7-6" fill="none" stroke="#7dd3fc" stroke-width="2.4" stroke-linecap="round"/><circle cx="16" cy="7.5" r="2" fill="#38bdf8"/>`
  ),
  airport: makeIcon(
    `<circle cx="16" cy="16" r="13" fill="rgba(8,14,28,0.9)" stroke="#a78bfa" stroke-width="2"/><path d="M16 7 L18.2 14 L24 17 L24 19 L18.2 17.5 L17.8 22.5 L20 24 L20 25.5 L16 24.4 L12 25.5 L12 24 L14.2 22.5 L13.8 17.5 L8 19 L8 17 L13.8 14 Z" fill="#c4b5fd"/>`
  ),
  power_plant: makeIcon(
    `<circle cx="16" cy="16" r="12.5" fill="rgba(22,16,6,0.9)" stroke="#fbbf24" stroke-width="2"/><path d="M17.5 6 L10 17 h5.5 L14 26 L22 14.5 h-5.5 Z" fill="#fde047"/>`
  ),
  substation: makeIcon(
    `<circle cx="16" cy="16" r="10" fill="rgba(22,16,6,0.88)" stroke="#fcd34d" stroke-width="1.8"/><circle cx="16" cy="16" r="3.5" fill="#fde047"/>`
  ),
  refinery: makeIcon(
    `<circle cx="16" cy="16" r="12.5" fill="rgba(24,11,5,0.9)" stroke="#f97316" stroke-width="2"/><path d="M16 6.5 C16 6.5 23 14.2 23 19 a7 7 0 0 1 -14 0 c0 -4.8 7 -12.5 7 -12.5 Z" fill="#fb923c"/>`
  ),
  chokepoint: makeIcon(
    `<path d="M16 3 L29 16 L16 29 L3 16 Z" fill="rgba(6,24,36,0.9)" stroke="#22d3ee" stroke-width="2.4"/><circle cx="16" cy="16" r="3.2" fill="#ecfeff"/>`
  ),
  earthquake: makeIcon(
    `<circle cx="16" cy="16" r="13.5" fill="rgba(244,63,94,0.22)" stroke="#fb7185" stroke-width="2"/><circle cx="16" cy="16" r="8.5" fill="rgba(244,63,94,0.35)" stroke="#fda4af" stroke-width="1.8"/><circle cx="16" cy="16" r="4" fill="#f43f5e" stroke="#fff" stroke-width="1.2"/>`
  ),
  thermal: makeIcon(
    `<circle cx="16" cy="16" r="13" fill="rgba(30,10,5,0.9)" stroke="#f97316" stroke-width="2"/><path d="M16 6 c3 4 6 6.5 6 11 a6 6 0 0 1 -12 0 c0-2.5 1.3-4.6 3-6.5 0 2 1 3 2 3 0-3.2 1-5 1-7.5 Z" fill="#fb923c"/>`
  ),
  news: makeIcon(
    `<path d="M16 3 L28 16 L16 29 L4 16 Z" fill="rgba(36,24,4,0.92)" stroke="#fbbf24" stroke-width="2.2"/><rect x="14.5" y="10" width="3" height="8" rx="1" fill="#fef08a"/><circle cx="16" cy="21.5" r="1.8" fill="#fef08a"/>`
  ),
} as const;

export function getEntityIcon(entityType: string): IconSpec {
  if (entityType === "port") return ICONS.port;
  if (entityType === "airport") return ICONS.airport;
  if (entityType === "power_plant") return ICONS.power_plant;
  if (entityType === "substation") return ICONS.substation;
  if (entityType === "refinery") return ICONS.refinery;
  if (entityType === "chokepoint") return ICONS.chokepoint;
  return ICONS.port;
}
