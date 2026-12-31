/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./app/**/*.{js,ts,jsx,tsx,mdx}",
    "./components/**/*.{js,ts,jsx,tsx,mdx}",
    "./lib/**/*.{js,ts,jsx,tsx,mdx}",
    "./design/**/*.{js,ts,jsx,tsx,mdx}",
  ],
  theme: {
    extend: {
      colors: {
        // Pure monochrome smoked glass palette (NO blue/cyan/purple chrome)
        void: "var(--bg-void)",
        canvas: "var(--bg-void)",
        sunken: "var(--bg-sunken)",
        surface: "var(--bg-surface)",
        elevated: "var(--bg-elevated)",
        rule: "var(--border-outer)",
        ruleSubtle: "var(--border-inner)",
        ruleCtrl: "var(--border-outer)",
        ruleCtrlHover: "var(--border-top-highlight)",
        ink: "var(--ink-primary)",
        inkSecondary: "var(--ink-secondary)",
        inkMuted: "var(--ink-secondary)",
        inkDim: "var(--ink-muted)",
        inkSubtle: "var(--ink-muted)",
        // Accent mapped to crisp monochrome white for chrome; semantic accents separate
        accent: "var(--ink-primary)",
        focusRing: "rgba(255, 255, 255, 0.55)",
        ok: "var(--signal-ok)",
        warn: "var(--signal-warn)",
        warnSoft: "var(--signal-warn-soft)",
        crit: "var(--signal-crit)",
        // Compatibility aliases for secondary tabs (CausalGraph, SensorHealth, MarketShadow)
        obsidian: "var(--bg-void)",
        panel: "var(--bg-surface)",
        panelAlt: "var(--bg-elevated)",
        hairline: "var(--border-inner)",
        textMuted: "var(--ink-secondary)",
        signalCyan: "var(--ink-primary)",
        signalAmber: "var(--signal-warn)",
        signalCrimson: "var(--signal-crit)",
        signalEmerald: "var(--signal-ok)",
      },
      fontFamily: {
        sans: ["var(--font-inter)", "Inter", "ui-sans-serif", "system-ui", "sans-serif"],
        mono: ["var(--font-plex-mono)", "IBM Plex Mono", "ui-monospace", "SFMono-Regular", "monospace"],
      },
      fontSize: {
        meta: ["0.6875rem", { lineHeight: "1.35" }],
        body: ["0.75rem", { lineHeight: "1.4" }],
        section: ["0.8125rem", { lineHeight: "1.3" }],
        drawerTitle: ["1.0625rem", { lineHeight: "1.25" }],
      },
    },
  },
  plugins: [],
};
