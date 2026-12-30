/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./app/**/*.{js,ts,jsx,tsx,mdx}",
    "./components/**/*.{js,ts,jsx,tsx,mdx}",
    "./lib/**/*.{js,ts,jsx,tsx,mdx}",
  ],
  theme: {
    extend: {
      colors: {
        canvas: "#0B0D10",
        surface: "#101317",
        elevated: "#15191F",
        rule: "#22272F",
        ruleSubtle: "#191D24",
        ink: "#E6E9ED",
        inkMuted: "#8A939E",
        inkDim: "#5C6572",
        accent: "#6C9BC2",
        ok: "#6B9E78",
        warn: "#B89352",
        crit: "#B85D56",
        // Compatibility aliases mapped to the muted industrial palette
        obsidian: "#0B0D10",
        panel: "#101317",
        panelAlt: "#15191F",
        hairline: "#22272F",
        textMuted: "#8A939E",
        signalCyan: "#6C9BC2",
        signalAmber: "#B89352",
        signalCrimson: "#B85D56",
        signalEmerald: "#6B9E78",
      },
      fontFamily: {
        sans: ["var(--font-plex-sans)", "IBM Plex Sans", "ui-sans-serif", "system-ui", "sans-serif"],
        mono: ["var(--font-plex-mono)", "IBM Plex Mono", "ui-monospace", "SFMono-Regular", "monospace"],
      },
    },
  },
  plugins: [],
};
