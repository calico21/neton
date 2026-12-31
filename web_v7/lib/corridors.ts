/**
 * Tactical corridor bookmarks, category display metadata, and typed channel palette
 * for the Neton v7 Global Orbital Atlas (`320+` ROIs, `200+` arcs).
 */

import type { AtlasCategory, AtlasChannel } from "./types";

export const ATLAS_CATEGORY_META: Record<
  AtlasCategory,
  { label: string; short: string; color: string }
> = {
  chokepoint: { label: "Chokepoints", short: "Choke", color: "#E06C75" },
  port: { label: "Megaports", short: "Ports", color: "#61AFEF" },
  semiconductor: { label: "Semiconductors", short: "Semis", color: "#C678DD" },
  energy: { label: "Energy & LNG", short: "Energy", color: "#E5A04B" },
  minerals: { label: "Critical Minerals", short: "Minerals", color: "#56B6C2" },
  ai_power_space: { label: "AI, Power & Space", short: "AI/Power", color: "#7EC699" },
};

export const ATLAS_CATEGORY_ORDER: AtlasCategory[] = [
  "chokepoint",
  "port",
  "semiconductor",
  "energy",
  "minerals",
  "ai_power_space",
];

export const ATLAS_CHANNEL_META: Record<
  AtlasChannel,
  { label: string; color: string; short: string }
> = {
  supply_volume: { label: "Supply Volume", color: "#58A6FF", short: "Supply" },
  input_cost: { label: "Input Cost", color: "#E5A04B", short: "Cost" },
  revenue_demand: { label: "Revenue / Demand", color: "#5BB98C", short: "Demand" },
  regulatory_access: { label: "Regulatory Access", color: "#E06C75", short: "Reg" },
  liquidity_funding: { label: "Liquidity / Funding", color: "#B28AE8", short: "Fund" },
};

export interface CorridorBookmark {
  id: string;
  label: string;
  lat: number;
  lon: number;
  altMeters: number;
  categories: AtlasCategory[] | "all";
  enableSubsea?: boolean;
  description: string;
}

export const CORRIDOR_BOOKMARKS: CorridorBookmark[] = [
  {
    id: "global",
    label: "Global",
    lat: 22,
    lon: 28,
    altMeters: 16_500_000,
    categories: "all",
    description: "Full planetary view of 337 real ROIs and typed physical flows",
  },
  {
    id: "semis",
    label: "Semis Corridor",
    lat: 31,
    lon: 124,
    altMeters: 5_200_000,
    categories: ["semiconductor", "chokepoint"],
    description: "East Asia lithography, foundry, HBM, OSAT & Taiwan Strait corridor",
  },
  {
    id: "energy",
    label: "Energy Chokepoints",
    lat: 24,
    lon: 48,
    altMeters: 5_600_000,
    categories: ["energy", "chokepoint"],
    description: "Hormuz, Ras Tanura, Suez, Bab el-Mandeb & Indian Ocean crude/LNG lanes",
  },
  {
    id: "minerals",
    label: "Critical Minerals",
    lat: -18,
    lon: -66,
    altMeters: 6_800_000,
    categories: ["minerals", "port"],
    description: "Andean copper belt, Lithium Triangle & export terminals",
  },
  {
    id: "ai_belt",
    label: "AI Compute Belt",
    lat: 43,
    lon: -28,
    altMeters: 9_800_000,
    categories: ["ai_power_space", "semiconductor"],
    enableSubsea: true,
    description: "Transatlantic hyperscale DC alley, nuclear PPAs & subsea fiber",
  },
];
