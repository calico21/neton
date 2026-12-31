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
        sunken: "var(--bg-sunken)",
        canvas: "var(--bg-canvas)",
        surface: "var(--bg-surface)",
        elevated: "var(--bg-elevated)",
        rule: "var(--border-rule)",
        ruleSubtle: "var(--border-subtle)",
        ruleCtrl: "var(--border-ctrl)",
        ruleCtrlHover: "var(--border-ctrl-hover)",
        ink: "var(--ink-primary)",
        inkSecondary: "var(--ink-secondary)",
        inkMuted: "var(--ink-muted)",
        inkDim: "var(--ink-subtle)",
        inkSubtle: "var(--ink-subtle)",
        accent: "var(--accent)",
        focusRing: "var(--focus-ring)",
        ok: "var(--signal-ok)",
        warn: "var(--signal-warn)",
        crit: "var(--signal-crit)",
        // Compatibility aliases mapped to the matte slate palette
        obsidian: "var(--bg-canvas)",
        panel: "var(--bg-surface)",
        panelAlt: "var(--bg-elevated)",
        hairline: "var(--border-rule)",
        textMuted: "var(--ink-muted)",
        signalCyan: "var(--accent)",
        signalAmber: "var(--signal-warn)",
        signalCrimson: "var(--signal-crit)",
        signalEmerald: "var(--signal-ok)",
      },
      fontFamily: {
        sans: ["var(--font-plex-sans)", "IBM Plex Sans", "ui-sans-serif", "system-ui", "sans-serif"],
        mono: ["var(--font-plex-mono)", "IBM Plex Mono", "ui-monospace", "SFMono-Regular", "monospace"],
      },
      fontSize: {
        meta: ["0.6875rem", { lineHeight: "1.35" }], // 11px strict floor
        body: ["0.75rem", { lineHeight: "1.4" }], // 12px
        section: ["0.8125rem", { lineHeight: "1.3" }], // 13px
        drawerTitle: ["1rem", { lineHeight: "1.25" }], // 16px
      },
    },
  },
  plugins: [],
};
