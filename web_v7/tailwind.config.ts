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
        obsidian: "#090C10",
        panel: "#0F141B",
        panelAlt: "#141B24",
        hairline: "#212A36",
        signalCyan: "#38BDF8",
        signalAmber: "#F59E0B",
        signalCrimson: "#EF4444",
        signalEmerald: "#10B981",
        textMuted: "#8B98A9",
      },
      fontFamily: {
        mono: ["ui-monospace", "SFMono-Regular", "Menlo", "Monaco", "Consolas", "monospace"],
        sans: ["Inter", "ui-sans-serif", "system-ui", "sans-serif"],
      },
    },
  },
  plugins: [],
};
