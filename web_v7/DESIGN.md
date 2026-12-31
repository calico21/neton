# Neton v7 — Design System Specification (`DESIGN.md`)

> **Aesthetic:** *Black Smoked Glassmorphism over Deep Space* — full-bleed `100vw × 100vh` natural-color satellite Earth suspended in a quiet deep-space starfield (`#050709` → `#0A0D10`), framed by **4 minimal translucent black-glass capsules** (`Top Bar`, `Left Icon Rail`, `Right Inspector Card`, `Bottom Centered Timeline`).

## 1. Hard Visual Rules
1. **Zero blue/cyan/teal/purple in UI chrome** (bars, borders, buttons, icons, shadows, card backgrounds). Color lives strictly in: (a) the Earth globe & real satellite imagery, (b) the 294 typed network arcs/nodes on the globe, and (c) minimal semantic KPI/status accents (`#4CC38A`, `#D9A85B`, `#D66862`).
2. **Smoked black glass surface** (never milky gray, applied ONLY to the 4 floating capsules & open popovers for WebGL performance):
   - `background: linear-gradient(180deg, rgba(255,255,255,0.085) 0%, rgba(255,255,255,0) 28%), rgba(6,8,10,0.78);`
   - `backdrop-filter: blur(20px) saturate(110%);`
   - `border: 1px solid rgba(255,255,255,0.13); border-top-color: rgba(255,255,255,0.24);`
   - `box-shadow: inset 0 1px 0 rgba(255,255,255,0.16), 0 14px 42px rgba(0,0,0,0.65);`
3. **Typography:** `Inter` (`next/font/google`) for all UI chrome, `tabular-nums` on every metric, coordinate, and UTC clock. `IBM Plex Mono` reserved for SHA-256 / TLE / code fragments.
4. **Zero permanent labels or legends on the globe:** Only subtle coastlines, natural-color imagery (**no clouds by default**), harmonic multi-color connection arcs, monochrome minimalist satellites with thin dashed orbits, and **real 3D projected ground squares with 4 pyramid edge lines**. Hover/selection tooltips render exclusively as small black-glass HTML overlays.
5. **Zero fake data:** All counters reflect real payloads (`20 SATS • 337 ROIs • 294 ARCS`). Missing series/metrics render honest placeholders (`—`, `No trailing series`, `Partial swath coverage`).

## 2. Exact Color Tokens
Centralized in `design/tokens.ts`, `app/globals.css`, `tailwind.config.ts`, and `components/globe/globe_theme.ts`:
- Void / Space: `#050709` → `#0A0D10`
- Glass panel: `rgba(6, 8, 10, 0.78)`
- Inner surface (KPI tiles, inputs, pills): `rgba(255, 255, 255, 0.03)`
- Borders (outer / top highlight / inner): `rgba(255,255,255,0.13)` / `rgba(255,255,255,0.24)` / `rgba(255,255,255,0.08)`
- Inks (primary / secondary / muted): `#F2F4F7` / `#8E949E` / `#5F6670`
- Semantic OK / `LIVE` / Vessels: `#4CC38A`
- Semantic Warning / Berths / Active sensor pill / Timeline knob halo: `#D9A85B` (`#E6BE7A` text)
- Semantic Alert / High cloud / Disruption: `#D66862`
- Primary CTA (`Inspect ROI`) & active rail slot: `#FFFFFF` bg / `#0B0D0F` ink

### Globe-Only Data Arc Palette (Never in Chrome)
- `#4DA6E8` (Europe / Mediterranean / `supply_volume`)
- `#49C596` (coastal / regional)
- `#E5B869` (strategic trunks Gibraltar–Suez–Hormuz–Singapore / `input_cost`)
- `#E06C5E` (critical / disruption / `regulatory_access`)
- `#9A7FD1` (`revenue_demand` / `liquidity_funding`)

## 3. Floating 4-Module Layout (`1440×810` Reference Proportions)
- **Top Bar:** `top: 16px, left: 20px, right: 20px, height: 52px, radius: 14px` — `<NetonLogo />` + `Neton` | 4 tabs (active dot `3px` below) | Search pill `⌘K` | `{sats} SATS • {rois} ROIs • {arcs} ARCS` + `LIVE • HH:MM UTC`.
- **Left Icon Rail:** `left: 20px, top: 50%, width: 52px, radius: 14px` — `Globe`, `Network`, `Activity`, `BarChart2` | divider `24px` | `Ruler`, `Columns2`, `Layers`, `3D/2.5D/2D`, `Settings`. All popovers closed by default.
- **Right Floating Inspector (`RoiHeroCard`):** `right: 20px, top: 50%, width: 300px, max-height: calc(100vh - 140px), radius: 16px` — full-bleed real satellite thumbnail (`~176px`) fading smoothly into black glass, ROI name + coords/sector, `2×2` KPI tiles, `7D Activity Trend` sparkline (or honest `No trailing series`), `S1`/`S2`/`IR` pills, white `Inspect ROI` button opening the full detailed drawer.
- **Bottom Centered Timeline:** `bottom: 18px, left: 50%, width: clamp(560px, 52vw, 760px), height: 46px, radius: 12px` — `SkipBack`/`Play`/`Pause` | tick ruler with 5 trailing dates & warm-halo thumb | `Tᵥ: YYYY-MM-DD HH:mm UTC` + `Tₖ` popover button.
- **Responsive (`< 1024px`):** Right Inspector collapses to a bottom sheet/toggleable drawer; top bar stays single-line without overflow; rail compacts cleanly.

## 4. Cesium Invariants (Preserved)
- `requestRenderMode: true` (`scene.requestRender()` only on state/camera/hover/play tick).
- Solar terminator as equirectangular `SingleTileImageryProvider` (`512×256`), bucketed `>= 60 s`, double-buffered.
- Real globe occlusion (`disableDepthTestDistance: 0` at orbital altitudes, `scene.globe.translucency.enabled = false`, no `depthFailMaterial`, `Cesium.EllipsoidalOccluder` in 3D).
- Real transparent WebGL canvas (`alpha: true`, `scene.backgroundColor = Color.TRANSPARENT` or `#050709` with light starfield `SkyBox`) so stars shine behind the globe across `3D`, `2.5D`, and `2D`.
