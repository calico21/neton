/**
 * Centralized design tokens for Neton v7 — Black Smoked Glassmorphism over deep space.
 * STRICT RULE: Zero blue, cyan, teal, or purple anywhere in UI chrome.
 * Color lives ONLY on: (1) Earth & real satellite imagery, (2) globe network arcs/nodes,
 * and (3) minimal semantic KPI/status accents (#4CC38A, #D9A85B, #D66862).
 */

export const NETON_PALETTE = {
  // Deep space void
  void: "#050709",
  voidHigh: "#0A0D10",

  // Black smoked translucent glass surfaces (never milky gray)
  glassBg: "rgba(6, 8, 10, 0.78)",
  glassBgPopover: "rgba(7, 9, 12, 0.88)",
  innerSurface: "rgba(255, 255, 255, 0.03)",
  innerSurfaceHover: "rgba(255, 255, 255, 0.06)",
  searchBg: "rgba(255, 255, 255, 0.035)",

  // Neutral hairline borders
  borderOuter: "rgba(255, 255, 255, 0.13)",
  borderTopHighlight: "rgba(255, 255, 255, 0.24)",
  borderInner: "rgba(255, 255, 255, 0.08)",
  borderDivider: "rgba(255, 255, 255, 0.13)",

  // Monochrome UI inks
  inkPrimary: "#F2F4F7",
  inkSecondary: "#8E949E",
  inkMuted: "#5F6670",

  // Semantic accents ONLY for metrics, sparkline, and LIVE status
  ok: "#4CC38A",
  warn: "#D9A85B",
  warnSoft: "#E6BE7A",
  crit: "#D66862",

  // Solid inverted primary button / active rail slot
  primaryBg: "#FFFFFF",
  primaryBgHover: "#E8EAED",
  primaryInk: "#0B0D0F",

  // Active pill (S2/S1/IR sensor selector)
  sensorActiveBg: "rgba(217, 168, 91, 0.16)",
  sensorActiveBorder: "rgba(217, 168, 91, 0.55)",
  sensorActiveInk: "#E6BE7A",
} as const;

// Data-only globe connection palettes (never used for UI chrome)
export const NETON_CATEGORY_COLORS = {
  chokepoint: "#E06C5E",
  port: "#4DA6E8",
  semiconductor: "#9A7FD1",
  energy: "#E5B869",
  minerals: "#49C596",
  ai_power_space: "#4DA6E8",
} as const;

export const NETON_CHANNEL_COLORS = {
  supply_volume: "#4DA6E8",
  input_cost: "#E5B869",
  revenue_demand: "#9A7FD1",
  regulatory_access: "#E06C5E",
  liquidity_funding: "#9A7FD1",
} as const;

export const NETON_LAYOUT = {
  topBarTopPx: 16,
  topBarInsetPx: 20,
  topBarHeightPx: 52,
  leftRailWidthPx: 52,
  leftRailInsetPx: 20,
  rightCardWidthPx: 300,
  rightCardInsetPx: 20,
  timelineBottomPx: 18,
  timelineHeightPx: 46,
} as const;
