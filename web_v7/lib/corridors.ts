/**
 * Tactical corridor bookmarks, category display metadata, and typed channel palette
 * for the Neton v7 Global Orbital Atlas (`337` ROIs, `294` arcs).
 * Colors sourced directly from centralized design tokens (zero chromatic confetti).
 */

import { NETON_CATEGORY_COLORS, NETON_CHANNEL_COLORS } from "@/design/tokens";
import type { AtlasCategory, AtlasChannel } from "./types";

export const ATLAS_CATEGORY_META: Record<
  AtlasCategory,
  { label: string; short: string; color: string }
> = {
  chokepoint: { label: "Chokepoints", short: "Choke", color: NETON_CATEGORY_COLORS.chokepoint },
  port: { label: "Megaports", short: "Ports", color: NETON_CATEGORY_COLORS.port },
  semiconductor: { label: "Semiconductors", short: "Semis", color: NETON_CATEGORY_COLORS.semiconductor },
  energy: { label: "Energy & LNG", short: "Energy", color: NETON_CATEGORY_COLORS.energy },
  minerals: { label: "Critical Minerals", short: "Minerals", color: NETON_CATEGORY_COLORS.minerals },
  ai_power_space: { label: "AI, Power & Space", short: "AI/Power", color: NETON_CATEGORY_COLORS.ai_power_space },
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
  supply_volume: { label: "Supply Volume", color: NETON_CHANNEL_COLORS.supply_volume, short: "Supply" },
  input_cost: { label: "Input Cost", color: NETON_CHANNEL_COLORS.input_cost, short: "Cost" },
  revenue_demand: { label: "Revenue / Demand", color: NETON_CHANNEL_COLORS.revenue_demand, short: "Demand" },
  regulatory_access: { label: "Regulatory Access", color: NETON_CHANNEL_COLORS.regulatory_access, short: "Reg" },
  liquidity_funding: { label: "Liquidity / Funding", color: NETON_CHANNEL_COLORS.liquidity_funding, short: "Fund" },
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
