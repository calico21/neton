/**
 * Centralized UI design tokens for Neton v7 — "Cartographic Slate Observatory".
 * Single source of truth mirrored by CSS custom properties in app/globals.css
 * and Tailwind colors in tailwind.config.ts.
 *
 * All text tokens verified >= 4.93:1 against sunken (#0A0C0F), canvas (#0E1115),
 * surface (#14181E), and elevated (#1B2028) surfaces (WCAG 1.4.3 AA).
 * Control borders verified >= 3.06:1 against surface/canvas (WCAG 1.4.11).
 */

export const NETON_PALETTE = {
  // Neutral matte graphite-slate surfaces
  sunken: "#0A0C0F",
  canvas: "#0E1115",
  surface: "#14181E",
  elevated: "#1B2028",

  // Structural & interactive rules
  borderSubtle: "#1F252E",
  borderRule: "#2B333F",
  borderCtrl: "#5B6676",
  borderCtrlHover: "#6D798B",

  // Typography inks (all >= 4.93:1 on elevated)
  inkPrimary: "#E8ECF1",
  inkSecondary: "#B1BAC6",
  inkMuted: "#8C96A5",
  inkSubtle: "#838E9E",

  // Semantic accents (desaturated, non-neon)
  accent: "#74A6CF",
  focusRing: "#7EB2DC",
  ok: "#74AE82",
  warn: "#CFA45E",
  crit: "#D4726A",
} as const;

export const NETON_CATEGORY_COLORS = {
  chokepoint: "#CF7268",
  port: "#6E9EC4",
  semiconductor: "#9E8CB0",
  energy: "#C99D5B",
  minerals: "#64A19E",
  ai_power_space: "#73A682",
} as const;

export const NETON_CHANNEL_COLORS = {
  supply_volume: "#6E9EC4",
  input_cost: "#C99D5B",
  revenue_demand: "#73A682",
  regulatory_access: "#CF7268",
  liquidity_funding: "#9E8CB0",
} as const;

export const NETON_LAYOUT = {
  topBarHeightPx: 44,
  bottomTimelineHeightPx: 48,
  leftRailWidthPx: 280,
  rightDrawerWidthPx: 432,
  rightDrawerWidthWidePx: 460,
} as const;

export const NETON_TYPE = {
  titleRem: "1rem", // 16px
  sectionRem: "0.8125rem", // 13px
  bodyRem: "0.75rem", // 12px
  metaRem: "0.6875rem", // 11px — strict readable floor
} as const;
