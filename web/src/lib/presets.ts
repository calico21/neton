import type { GraphGroup, ViewState } from "../types/api";

export const GIBRALTAR_VIEW: ViewState = {
  longitude: -5.45,
  latitude: 36.02,
  zoom: 8.6,
  minZoom: 0.8,
  maxZoom: 14,
};

export const IBERIA_VIEW: ViewState = {
  longitude: -4.2,
  latitude: 38.8,
  zoom: 4.8,
  minZoom: 0.8,
  maxZoom: 14,
};

export const BALTIC_VIEW: ViewState = {
  longitude: 26.8,
  latitude: 60.05,
  zoom: 6.2,
  minZoom: 0.8,
  maxZoom: 14,
};

export const GLOBAL_VIEW: ViewState = {
  longitude: 10.0,
  latitude: 28.0,
  zoom: 1.5,
  minZoom: 0.8,
  maxZoom: 14,
};

export const EU_MILAIR_VIEW: ViewState = {
  longitude: 8.5,
  latitude: 49.5,
  zoom: 4.3,
  minZoom: 0.8,
  maxZoom: 14,
};

export const HORMUZ_VIEW: ViewState = {
  longitude: 56.2,
  latitude: 26.3,
  zoom: 6.4,
  minZoom: 0.8,
  maxZoom: 14,
};

export const SUEZ_VIEW: ViewState = {
  longitude: 37.5,
  latitude: 21.5,
  zoom: 4.5,
  minZoom: 0.8,
  maxZoom: 14,
};

export const TAIWAN_VIEW: ViewState = {
  longitude: 120.4,
  latitude: 23.9,
  zoom: 6.2,
  minZoom: 0.8,
  maxZoom: 14,
};

export const BLACK_SEA_VIEW: ViewState = {
  longitude: 34.0,
  latitude: 42.5,
  zoom: 5.0,
  minZoom: 0.8,
  maxZoom: 14,
};

export const CUBA_FL_VIEW: ViewState = {
  longitude: -79.4,
  latitude: 22.8,
  zoom: 4.8,
  minZoom: 0.8,
  maxZoom: 14,
};

export const HAVANA_PORT_VIEW: ViewState = {
  longitude: -82.32,
  latitude: 23.04,
  zoom: 9.8,
  minZoom: 0.8,
  maxZoom: 14,
};

export interface CameraPreset {
  id: string;
  label: string;
  aoi: string;
  global: boolean;
  view: ViewState;
}

export const CAMERA_PRESETS: CameraPreset[] = [
  { id: "global", label: "Global", aoi: "gibraltar_wmed", global: true, view: GLOBAL_VIEW },
  { id: "gibraltar_wmed", label: "Gibraltar", aoi: "gibraltar_wmed", global: false, view: GIBRALTAR_VIEW },
  { id: "baltic_ais", label: "Baltic", aoi: "baltic_ais", global: false, view: BALTIC_VIEW },
  { id: "cuba_fl", label: "Cuba / FL", aoi: "cuba_florida_strait", global: true, view: CUBA_FL_VIEW },
  { id: "havana_port", label: "Havana", aoi: "cuba_florida_strait", global: false, view: HAVANA_PORT_VIEW },
  { id: "eu_core", label: "EU", aoi: "eu_core", global: true, view: EU_MILAIR_VIEW },
  { id: "hormuz_gulf", label: "Hormuz", aoi: "hormuz_gulf", global: true, view: HORMUZ_VIEW },
  { id: "suez_red_sea", label: "Suez", aoi: "suez_red_sea", global: true, view: SUEZ_VIEW },
  { id: "taiwan_strait", label: "Taiwan", aoi: "taiwan_strait", global: true, view: TAIWAN_VIEW },
  { id: "black_sea_east_med", label: "Black Sea", aoi: "black_sea_east_med", global: true, view: BLACK_SEA_VIEW },
];

export const EMERGENCY_SQUAWKS = new Set(["7500", "7600", "7700"]);

export const MAJOR_NODE_NAMES = new Set([
  "Port of Algeciras",
  "Tangier Med Port",
  "Port of Ceuta",
  "Strait of Gibraltar TSS Center",
  "Gibraltar International Airport",
  "Royal Air Force Gibraltar",
  "Port of Helsinki",
  "Port of Turku",
  "MacDill AFB",
  "Cecil Airport",
  "NAS Key West",
  "San Antonio de los Baños Airfield",
  "Port of Havana",
  "Port of Matanzas",
  "Port of Mariel",
  "Guantánamo Bay Naval Base",
  "Florida Strait Chokepoint",
]);

export function toIsoInput(iso: string): string {
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso.slice(0, 19) + "Z";
  return dt.toISOString().slice(0, 19) + "Z";
}

export function stepIso(iso: string, deltaMinutes: number): string {
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return new Date(dt.getTime() + deltaMinutes * 60_000).toISOString().slice(0, 19) + "Z";
}

export function formatUtcShort(iso: string | null | undefined): string {
  if (!iso) return "—";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso.slice(0, 16);
  return dt.toISOString().slice(0, 16).replace("T", " ") + "Z";
}

export function formatFlightLevel(altM: number | null | undefined): string {
  if (altM === null || altM === undefined) return "SFC";
  const fl = Math.round((altM * 3.28084) / 100);
  return fl >= 100 ? `FL${fl}` : `${Math.round(altM)}m`;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function formatCompactNum(n: number): string {
  if (Math.abs(n) >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (Math.abs(n) >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return n.toFixed(Math.abs(n) >= 10 ? 0 : 1);
}

export function haversineKm(lat1: number, lon1: number, lat2: number, lon2: number): number {
  const r = 6371.0;
  const dLat = ((lat2 - lat1) * Math.PI) / 180;
  const dLon = ((lon2 - lon1) * Math.PI) / 180;
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos((lat1 * Math.PI) / 180) *
      Math.cos((lat2 * Math.PI) / 180) *
      Math.sin(dLon / 2) ** 2;
  return r * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

export function domainColor(domain: string): string {
  switch (domain) {
    case "aviation":
      return "#9aa3ae";
    case "maritime":
      return "#4f8a94";
    case "space":
      return "#b8c0ca";
    case "earth":
      return "#c78a2e";
    case "infra":
      return "#b3743a";
    case "geopolitics":
      return "#c93b43";
    case "cyber":
      return "#9aa3ae";
    case "macro":
      return "#6f9e7e";
    default:
      return "#6b7280";
  }
}

export function severityColor(sev: string): string {
  switch (sev.toLowerCase()) {
    case "critical":
      return "#c93b43";
    case "high":
      return "#c78a2e";
    case "medium":
      return "#b3743a";
    case "low":
      return "#4f8a94";
    default:
      return "#6b7280";
  }
}

export function groupColor(group: GraphGroup): string {
  switch (group) {
    case "sanctions":
      return "#c93b43";
    case "ew":
      return "#c78a2e";
    case "corporate":
      return "#6f9e7e";
    case "seismic_infra":
      return "#b3743a";
    case "clusters":
      return "#9aa3ae";
    case "news_web":
      return "#c9ccd1";
    case "geo_cooc":
      return "#4f8a94";
  }
}

export function groupLabel(group: GraphGroup): string {
  switch (group) {
    case "sanctions":
      return "Sanctions";
    case "ew":
      return "EW / GNSS";
    case "corporate":
      return "Corporate";
    case "seismic_infra":
      return "Seismic / Infra";
    case "clusters":
      return "Clusters";
    case "news_web":
      return "News & Event Web";
    case "geo_cooc":
      return "Geo Co-occ";
  }
}
