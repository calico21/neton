# Neton v7 — Orbital Globe Visual & UX Design Specification (`DESIGN.md`)

> **Design Direction:** *Cartographic Slate Observatory* — a calm, high-legibility analytical workstation modeled on printed hydrographic and aeronautical reference charts laid on matte dark slate, built for multi-hour sessions without eye fatigue. Zero sci-fi HUD tropes, zero neon glow, zero glassmorphism over WebGL, zero chromatic confetti.

---

## 1. Fase 1 — Auditoría Visual Real (`1440×900`, `http://localhost:3000`)

Capturas de referencia (antes del rediseño):
- **Global (`15.80k km`):** `step_4_shot_1.png`
- **Oriente Medio / India (`6.41k km`):** `step_14_shot_1.png`
- **Suez Canal (`37 km`):** `step_20_shot_1.png`
- **Rotterdam Maasvlakte (`1.5 km`):** `step_30_shot_1.png`

### Salud técnica base observada
- `0` errores HTTP `4xx`/`5xx` en todas las ventanas capturadas (`localhost:3000`, NASA GIBS, Esri).
- `0` errores de consola en HUD; contadores de tiles `0 err` en las 4 vistas (`78`, `252`, `282`, `12` ok).
- Conteos reales activos: `20` satélites, `337` ROIs, `294` arcos, `180` hazards, `3` cloud fallback, `9` AI detections, `20` chips R2, `35` ROIs en Watchlist.

### Defectos concretos detectados

#### A. Globales y de Chrome (HTML/DOM)
1. **Desbordamiento del shell (`1322×938` / `1527px`):** `<header>` (`42px`) + rail (`848px`) + `<footer>` (`48px`) suman `938px > 900px`, y el Inspector derecho superpuesto (`position: absolute`, `480px`) se come los controles y desborda el ancho útil.
2. **Colisión directa del Inspector derecho (`z-20`) con barras flotantes y telemetría:** En Suez (`37 km`) y Rotterdam (`1.5 km`), el drawer tapa `Choke..AI/Power`, `All ch` y la mitad derecha de la barra inferior (`Tiles · 282 ok · 0 err · 428 ms · Events 89`).
3. **Tres controles etiquetados `"Auto"` en el rail izquierdo:** `Source: Auto`, `Band: Auto` y `Auto: 30m` apilados con escasa jerarquía semántica.
4. **Rail izquierdo apretado y tipografía ilegible:** Uso generalizado de `9.5px–10.5px` y `#5C6572` sobre `#101317` (~`3.0:1`, **falla WCAG AA 4.5:1**). El Watchlist queda estrangulado a **`178.75px`** (~2.2 filas visibles de 35 ROIs) y trunca agresivamente con `...`.
5. **Barra flotante de 2 filas sobre el globo:** `Corridors` + `All` + 6 categorías arriba, y `3D/2.5D/2D` + `Global Net` + `Flow` + `T` + `K` + `Hazards` + `Shock` + `Sitrep` + `<select>` abajo, invadiendo el limbo superior del planeta y las órbitas.
6. **Colisiones de tooltips en hover:** Al pasar sobre un ROI o satélite aparecen dos cajas flotantes: arriba-izquierda (tapa `Global`–`Energy Chokepoints`) y abajo-izquierda (tapa por completo `Data attribution`).
7. **`Data attribution` sin fondo ni contraste:** Texto desnudo (`101×13px`) sobre desierto claro, nubes o chips borrosos.

#### B. Cartografía / WebGL (Cesium)
1. **Corte polar duro y grieta de pasada GIBS (Global & Oriente Medio):** Las tiles WebMercator `VIIRS_NOAA20` se cortan en ~85°N con un casquete circular duro y muestran una franja negra dentada cruzando Europa/Libia/Sudán/Chad/Congo (hueco orbital en la pasada del día `2026-12-31`).
2. **Base satelital excesivamente brillante/saturada:** Esri (`brightness: 0.88, saturation: 0.90`) y GIBS sin atenuación compiten con todos los marcadores, líneas y etiquetas.
3. **Confeti multicolor de 337 ROIs:** Todos los nodos usan paleta saturada tipo editor de código (`#E06C75`, `#61AFEF`, `#C678DD`, `#E5A04B`, `#56B6C2`, `#7EC699`) con borde negro grueso (`1.9px`), compitiendo contra etiquetas enormes y borrosas de `Esri Reference` (`alpha: 0.42`).
4. **Colisión severa de etiquetas en zonas densas (Golfo Pérsico / India):** En Oriente Medio (`6.41k km`), ~8 etiquetas (`Ras Tanura`, `Abqaiq`, `Hormuz`, `Fujairah`, `Kharg`, `Basra`, `Ruwais`, `Ras Laffan`) se apilan encima de decenas de triángulos naranjas formando una mancha ilegible. `Bab el-Mandeb` pisa `Djibouti`, `Jamnagar` pisa `Ahmedabad`, `Suez Canal` pisa `Great Bitter Lake`.
5. **Telaraña de ~20 órbitas y arcos con *glow*:** Las pistas orbitales saturan el perímetro del globo en reposo (`0.95px`, `0.34` alpha past). Los arcos usan `PolylineGlowMaterialProperty`, emborronando las líneas sobre nubes claras.
6. **Rotterdam (`1.5 km`) emborronado por chip R2 de baja resolución:** En modo `Auto`, el chip `S1` de **`85.94 m GSD`** se estira al 90% de opacidad a **`2.0 m/px`**, tapando por completo la imagen Esri ≤1 m y dejando un borrón pastel bajo polígonos finos. Además, en el comparador del drawer `T_t 2026-12-29` aparece completamente negro (hueco real de pasada S1) frente a una banda diagonal de `T_t-1 2026-12-23`.
7. **Sincronización de cámara/URL al hacer zoom:** Se detectó un salto de vuelta hacia Suez (`30.21°N 32.47°E`) al hacer scroll tras volar a Rotterdam mientras la URL mantenía `roi=roi_rotterdam_approach` y quedaba un readout hover obsoleto.

---

## 2. Principios de Diseño Propios (Cero "AI Slop")

1. **Silencio visual primero:** La imagen terrestre y los datos activos son los protagonistas. Cada elemento de chrome debe justificar su presencia permanente; lo secundario se revela bajo demanda (`popover`, `<details>`, drawer).
2. **Sin trucos decorativos:** Prohibidos *glows* de neón, *backdrop-blur* recargado sobre WebGL, corchetes/retículas de película sci-fi y bordes dobles. La profundidad se construye únicamente con tres escalones de luminancia mate y divisores de `1px`.
3. **Jerarquía por forma, tamaño y luminancia — no solo color (WCAG 1.4.1):** `ACTIVE_CHIP` (`35` ROIs) vs `STRATEGIC_ATLAS` (`302` ROIs) se diferencian en diámetro, anillo y opacidad además de tono. Los botones activos usan `aria-pressed` / subrayado estructural además de cambio de color.
4. **Legibilidad sostenida en sesiones largas:** Base pizarra grafito cálida (`#0E1115`, nunca negro puro `#000`), tipografía mínima `0.6875rem` (`11px`), números tabulares (`tabular-nums`) en todas las coordenadas, conteos y timestamps.
5. **Una sola fuente de verdad:** Tokens HTML/CSS centralizados en `web_v7/design/tokens.ts` + `web_v7/app/globals.css`, y parámetros visuales WebGL/Cesium centralizados en `web_v7/components/globe/globe_theme.ts`.

---

## 3. Sistema de Color y Contraste Verificado (WCAG AA)

Todos los ratios se calcularon matemáticamente contra `canvas (#0E1115)`, `surface (#14181E)` y `elevated (#1B2028)`.

### Superficies y bordes
| Token | Hex | Función |
| :--- | :--- | :--- |
| `--bg-sunken` | `#0A0C0F` | Inputs, tracks de slider, scrim de espacio exterior |
| `--bg-canvas` | `#0E1115` | Fondo principal y base WebGL del globo |
| `--bg-surface` | `#14181E` | Header, rail izquierdo, drawer inspector, footer |
| `--bg-elevated` | `#1B2028` | Hover de filas, popovers, chips activos |
| `--border-subtle` | `#1F252E` | Divisores internos entre filas de lista |
| `--border-rule` | `#2B333F` | Contornos estructurales entre paneles |
| `--border-ctrl` | `#5B6676` | Borde de inputs/controles (`3.25:1` canvas / `3.06:1` surface — WCAG 1.4.11) |
| `--border-ctrl-hover` | `#6D798B` | Hover/activo sobre superficies elevadas |

### Tipografía y acentos semánticos (todos ≥ 4.9:1 sobre `elevated`)
| Token | Hex | vs `canvas` | vs `surface` | vs `elevated` | Uso |
| :--- | :--- | :---: | :---: | :---: | :--- |
| `--ink-primary` | `#E8ECF1` | 15.95:1 | 15.01:1 | 13.79:1 | Títulos, valores activos, foco |
| `--ink-secondary` | `#B1BAC6` | 9.65:1 | 9.08:1 | 8.34:1 | Labels de controles, filas |
| `--ink-muted` | `#8C96A5` | 6.33:1 | 5.95:1 | 5.47:1 | Metadatos, unidades, ejes |
| `--ink-subtle` | `#838E9E` | 5.70:1 | 5.37:1 | 4.93:1 | Etiquetas terciarias, ayudas |
| `--accent` | `#74A6CF` | 7.30:1 | 6.87:1 | 6.31:1 | Selección, pestaña activa, `T_v` |
| `--focus-ring` | `#7EB2DC` | 8.37:1 | 7.88:1 | 7.24:1 | Outline `:focus-visible` (2px, offset 2px) |
| `--signal-ok` | `#74AE82` | 7.32:1 | 6.89:1 | 6.32:1 | Live, corroborado, downstream |
| `--signal-warn` | `#CFA45E` | 8.22:1 | 7.74:1 | 7.11:1 | Replay, `T_k`, cloud fallback, upstream |
| `--signal-crit` | `#D4726A` | 5.78:1 | 5.44:1 | 5.00:1 | Contradicción, shock, alerta severa |

### Paleta cartográfica desaturada (categorías Atlas, cero confeti)
| Categoría | Hex | vs `canvas` | Notas |
| :--- | :--- | :---: | :--- |
| `chokepoint` | `#CF7268` | 5.64:1 | Terracota apagada |
| `port` | `#6E9EC4` | 6.62:1 | Azul pizarra marítimo |
| `semiconductor` | `#9E8CB0` | 6.16:1 | Malva mineral |
| `energy` | `#C99D5B` | 7.62:1 | Ocre industrial |
| `minerals` | `#64A19E` | 6.43:1 | Verde azulado mineral |
| `ai_power_space` | `#73A682` | 6.76:1 | Salvia técnica |

> `color-scheme: dark` en `:root` y reglas `@media (forced-colors: active)` + `prefers-reduced-motion` respetadas globalmente.

---

## 4. Escala Tipográfica (`rem`-based, IBM Plex Sans + Mono)

| Nivel | Tamaño | Peso / Familia | Line-height | Uso |
| :--- | :--- | :--- | :---: | :--- |
| Title | `1rem` (`16px`) | 600 Sans | `1.25` | Título del drawer (`RoiDrawer`, `AtlasRoiDrawer`) |
| Section | `0.8125rem` (`13px`) | 600 Sans | `1.3` | Marca `Neton`, headings de panel |
| Body / Control | `0.75rem` (`12px`) | 400–500 Sans | `1.4` | Tabs, filas de capas, nombres en Watchlist |
| Meta / Mono | `0.6875rem` (`11px`) | 400–500 Mono `tabular-nums` | `1.35` | Coordenadas, timestamps `T_v`/`T_k`, badges, conteos |
| Floor mínimo | **`0.6875rem` (`11px`)** | — | — | **Nada por debajo de `11px`** (elimina texto de `9–10px`) |

- Sin `height` fija en botones/tabs/badges que contienen texto (uso de `min-block-size`).
- Truncado visual con `text-overflow: ellipsis` + `min-inline-size: 0` preservando el nombre completo en DOM y accesible al enfocar/hover.

---

## 5. Arquitectura del Shell y Divulgación Progresiva

```
+-------------------------------------------------------------------------+
| <header> 44px: Neton v7 | Globe · Graph · Health · Market | Jump ⌘K  [Status ▾] |
+------------+----------------------------------------+-------------------+
| <aside>    | <main> flex-1 min-w-0 (WebGL Globe)    | <aside> (opcional)|
| 280px      | +------------------------------------+ | Docked flex       |
| (colaps.)  | | [Corridors▾] [Filter▾] | 3D|2.5|2D [Overlays▾] [Shock] [Sitrep] |
|            | +------------------------------------+ | w-[420px]         |
| ▸ Imagery  |                                        | xl:w-[460px]      |
| ▸ Layers   |           3D ORBITAL GLOBE             | Nunca tapa <main> |
| ▸ Options  |           (>85% despejado)             | ni barra inferior |
|            |                                        |                   |
| Watchlist  | [Data attribution scrim]               |                   |
| (flex-1,   | [Live UTC | Lat/Lon/Alt | GSD | Tiles | Hover]            |
| ~420px+)   +----------------------------------------+-------------------+
+------------+------------------------------------------------------------+
| <footer> 48px: [Live/Replay]  Valid T_v [===|===] 2026-12-30  Known T_k [===|===] |
+-------------------------------------------------------------------------+
```

### Decisiones clave de UX
1. **Viewport exacto `100dvh × 100vw` sin scroll de página:** `overflow: hidden` en raíz, flex row para `[Rail | Main | Inspector]`. Al abrir un ROI o satélite, el globo se redimensiona fluidamente sin que el drawer corte barras ni telemetría.
2. **Eliminación de `"Auto"` duplicado:**
   - **Feed** (`Smart LOD` / `Esri` / `S2` / `S1` / `Landsat` / `GIBS` / `R2`) — define *de dónde* vienen los píxeles.
   - **Band** (`Best` / `RGB` / `SWIR` / `IR` / `MNDWI` / `NDVI` / `NDWI` / `Thermal` / `SAR` / `Night` / `DIFF`) — define *qué banda* se visualiza.
   - Auto-refresco renombrado a **`Sync: 30m`**.
3. **Watchlist como foco primario del rail izquierdo:** `Imagery & Bands`, `Map Layers` y `Display Options` usan `<details>` nativos compactos (arrancando con `Imagery & Bands` cerrado o compacto en resumen de 1 línea y `Map Layers` accesible en 1 clic, o solo 1 abierto) garantizando **`>= 400px` para el Watchlist** (8–10 ROIs legibles simultáneamente con filtros `All | Pairs | Clouded | Alerts`).
4. **Barra superior del globo en una sola fila limpia (`role="toolbar"`):**
   - `Corridors ▾` (popover nativo `popover="auto"` con anclaje CSS): Global, Semis Corridor, Energy Chokepoints, Critical Minerals, AI Compute Belt.
   - `Categories ▾` (popover nativo multi-selección): All + las 6 categorías con swatch + etiqueta.
   - Segmented `3D | 2.5D | 2D`.
   - `Overlays ▾` (popover nativo): Arc mode (`Global Net`/`Focused`), `Flow`, `Terminator (T)`, `Subsea Cables (K)`, `Hazards`, filtro de canal `Channel`.
   - Botones de acción directa: `Shock` y `Sitrep` (con contador de alertas).
5. **Cero colisiones en la parte inferior:**
   - `cesium-viewer-bottom` (`Data attribution`) dentro de una cápsula oscura mate (`bg-surface/92`, `border-rule`, `11px`, contraste `≥5.5:1`) posicionada limpiamente **encima** de la barra de telemetría con margen `8px`.
   - El hover sobre ROI/satélite se muestra en la esquina inferior-derecha del canvas (o dentro de una ranura fija reservada del readout inferior) — **nunca** encima del toolbar ni sobre `Data attribution`.
   - La telemetría de cursor (`lat/lon`, `DAY/NIGHT`, `Near ...`) se integra en la misma fila única inferior sin crear una segunda barra apilada.
6. **Inspección de chips S1/S2 sin engaños visuales:** Cuando `T_t` tiene hueco de pasada real (ej. Rotterdam `2026-12-29` negro en SAR), el comparador muestra un rótulo sobrio `"No radar coverage in swath"` en el lado afectado en lugar de parecer un bug de render.

---

## 6. Estrategia Cartográfica en Cesium (`web_v7/components/globe/globe_theme.ts`)

1. **Balance de capas base (globo silencioso):**
   - Esri World Imagery: `brightness: 0.72`, `contrast: 1.05`, `saturation: 0.42` (evita blanco cegador y resalta los datos sin neón).
   - NASA GIBS rolling: `brightness: 0.74`, `contrast: 1.06`, `saturation: 0.48`, con `alpha` máxima `0.86` en vista orbital (`fade` suave antes de los bordes de zoom y en latitudes extremas) y **fallback automático** al día previo si hay huecos grandes; el `globe.baseColor` (`#11161E`) suaviza el borde polar junto con atmósfera fría sutil (`saturationShift: -0.70`, `brightnessShift: -0.40`).
   - `Esri Reference` labels: `alpha: 0.24` en vista global/regional y `0.18` cuando hay chip activo, para que no peleen con etiquetas de ROIs (`EUROPE`, `AFRICA`, `Great Bitter Lake`).
2. **Jerarquía de 337 ROIs (adiós confeti):**
   - Tier `ACTIVE_CHIP` (`35`): `pixelSize: 7.0`, borde `#0E1115` de `1.4px`, relleno en color de categoría ligeramente elevado.
   - Tier `STRATEGIC_ATLAS` (`302`): `pixelSize: 4.2` (importancia 5: `5.2`, 4: `4.4`, <4: `3.6`), sin borde negro pesado (`outlineWidth: 0.8`), `alpha: 0.78` — visibles como constelación ordenada, nunca ruido.
   - Al seleccionar/hover/shock: halo nítido `#E8ECF1` (`2px`), nodos fuera de cadena atenúan a `alpha: 0.16`.
3. **Presupuesto y motor greedy de decluttering de etiquetas (cero solapamiento):**
   - Se ejecuta en `moveEnd` + cambios de datos/selección (nunca por frame, preservando `requestRenderMode: true`).
   - Presupuesto por altitud de cámara:
     - Global (`> 10,000 km`): máx `12` etiquetas (solo `selected`/`hovered`/`shock` + top `ACTIVE_CHIP`/importancia 5).
     - Regional (`3,000 – 10,000 km`): máx `28` etiquetas.
     - Local (`< 3,000 km`): máx `45` etiquetas.
   - Proyección a pantalla vía `SceneTransforms.worldToWindowCoordinates` + prueba de colisión AABB con margen `8px horizontal / 4px vertical`. Prioridad estricta: `selected > hovered > shockSeed > alerted > ACTIVE_CHIP > importance desc`.
   - Nombres concisos en el mapa (ej. `"Suez Canal"` en lugar de `"Suez Canal (Port Said / Great Bitter Lake)"`), dejando el nombre completo para el Inspector y tooltip.
   - Etiquetas en `11px` `'IBM Plex Sans'` con outline fino de alto contraste `#0E1115` (`2.5px`) y relleno `#E2E7EE`.
4. **Arcos tipados nítidos (cero `PolylineGlowMaterialProperty`):**
   - En reposo global: `width: 0.85px`, `alpha: 0.20` (`Color` plano o dashed limpio si `animateFlow`).
   - En foco 1/2-hop: upstream `#C99D5B` (`width: 1.7px`, `alpha: 0.88`), downstream `#74AE82` (`width: 1.7px`, `alpha: 0.88`), contexto no conectado `alpha: 0.05`.
   - En Shock Sim: estrés propagado `#D4726A` / `#CFA45E` (`width: 1.6–2.8px`), resto `alpha: 0.04`.
5. **Órbitas de 20 satélites (cero telaraña):**
   - En reposo: trazo ultrafino `0.6px`, `alpha: 0.11` (pasado) / `0.07` (futuro dashed largo), sin saturar el limbo planetario.
   - Al seleccionar/hover un satélite: órbita destacada a `1.5px`, `alpha: 0.80` (pasado) / `0.55` (futuro).
   - Mantiene invariantes de oclusión real: `disableDepthTestDistance: 0` en órbita, `EllipsoidalOccluder`, `scene.globe.translucency.enabled = false`.
6. **Cables submarinos (735) y Hazards (180):**
   - Cables submarinos: `#4D96A8`, `0.75px`, `alpha: 0.30`.
   - Hazards USGS/EONET: radio y relleno reducidos (`fill alpha: 0.06`, `outline alpha: 0.45`, puntos `4.0–6.0px`) para no ahogar el Golfo Pérsico ni las etiquetas.
7. **Guarda de GSD en zoom cercano (fix Rotterdam `1.5 km`):**
   - Cuando la cámara baja de modo que `metersPerPixel < chipGsdMeters / 6` en modo `Auto` (ej. chip SAR de `85.94 m` visto a `2.0 m/px`), la capa R2 en el globo se atenúa automáticamente (`alpha` escalada o `0.15` outline-only) para revelar la base Esri ≤1 m nítida debajo de las máscaras vectoriales de detección, mostrando un indicador sutil en la barra inferior (`"R2 chip faded · 86m GSD"`). El usuario siempre puede fijar `Source: R2` para verlo al 100%.

---

## 7. Guías Exactas de `modern-web-guidance` Recuperadas y Aplicadas

Recuperadas vía `npx -y modern-web-guidance@latest`:
1. `color` y `contrast-color` — ratios WCAG 1.4.3 (`≥4.5:1`) y 1.4.11 (`≥3:1`), no depender solo del color, soporte `forced-colors: active`.
2. `typography` — escala en `rem`, `line-height` sin unidades, `tabular-nums`, sin alturas fijas en controles de texto, suelo `11px`.
3. `content-first-noise-reduction` — eliminación de overlays invasivos, barras persistentes `< 12%` del viewport, divulgación progresiva con `popover` y `<details>`.
4. `single-line-overflow` — truncado visual con `overflow: hidden; text-overflow: ellipsis; min-inline-size: 0` manteniendo el nombre completo en el DOM.
5. `accordion` — uso de `<details>` / `<summary>` nativos con chevron rotatorio CSS y `::details-content` progresivo (con fallback limpio).
6. `viewport-aware-dropdowns` — menús `popover="auto"` con `position-area` y `position-try-fallbacks: flip-block, flip-inline` (+ `@supports` fallback).
7. `tooltip` — tooltips ligeros accesibles y sin tapar barras ni `Data attribution`.
8. `slider` — `<input type="range">` nativo con pseudo-elementos WebKit/Firefox separados, `--control-value` y `:focus-visible` `≥3:1`.
9. `switch` — toggles accesibles con semántica `switch` / `aria-checked` y fallback CSS limpio.
10. `tabs` — tablist en una fila única con indicador estructural (`border-block-end` en `::after` vía `aria-selected="true"`).
11. `toolbar` — `role="toolbar"`, `role="group"`, `role="separator"`, `aria-pressed`, roving focus (`focusgroup` + fallback ligero).
12. `dialog` y `navigation-drawer` — Command Palette sobre `<dialog>` nativo (`showModal()`, `overscroll-behavior: contain`, `Esc` nativo) e inspector lateral limpio.
13. `scrollability-affordance-hints` — sombras sutiles automáticas en scroll vertical del Watchlist/Drawers (`container-type: scroll-state` + fallback de `background-attachment: local, scroll`).
14. `customize-scrollbar-color-and-thickness` y `browser-ui-theming` — `scrollbar-color`, `color-scheme: dark`, `accent-color` y `::selection` nativos (sin ocultar scrollbars ni usar `thin` inaccesible).
15. `css` y `design-token-reactivity` — capas `@layer`, propiedades lógicas, tokens semánticos en `:root`, `@container style()` como mejora progresiva.
16. `performance`, `interactions-in-complex-layouts`, `defer-rendering-heavy-content` y `large-scene-rendering` — `contain: layout style paint` en paneles aislados, `requestRenderMode: true`, declutter solo en `moveEnd`.
17. `motion` — transiciones solo en compositor (`opacity`, `transform`) y respeto estricto a `prefers-reduced-motion`.
18. `html`, `accessibility` y `declarative-dialog-popover-control` — landmarks semánticos (`<header>`, `<nav>`, `<aside>`, `<main>`, `<footer>`), `<button type="button">`, nombres accesibles y foco visible.

---

## 8. Plan de Archivos y Ownership Estricto (Fase 2)

| Dominio | Archivos | Responsabilidad |
| :--- | :--- | :--- |
| **Tokens & Estilos Base** | `web_v7/design/tokens.ts`, `web_v7/tailwind.config.ts`, `web_v7/app/globals.css`, `web_v7/app/layout.tsx` | Fuente única de verdad de color, tipografía, espaciado, sliders, scrollbars, popovers, attribution scrim |
| **UI / UX Shell & Drawers** | `web_v7/components/TerminalShell.tsx`, `web_v7/components/timetravel/TimeTravelBar.tsx`, `web_v7/components/inspector/*.tsx` | Flex-docked inspector, barra superior única, rail con `<details>` + Watchlist amplio, `popover` menus, `<dialog>` palette, controles renombrados (`Feed`/`Band`/`Sync`) |
| **Cartografía / WebGL** | `web_v7/components/globe/globe_theme.ts`, `web_v7/lib/corridors.ts`, `web_v7/components/globe/gibs_layers.ts`, `web_v7/components/globe/satellite_icons.ts`, `web_v7/components/globe/orbital_math.ts`, `web_v7/components/globe/useGlobalAtlasLayers.ts`, `web_v7/components/globe/OrbitalGlobe.tsx` | Desaturación basemap, polar/gap mitigation, jerarquía ROI, declutter greedy de etiquetas, órbitas hairline, arcos nítidos sin glow, fade de GSD cercano, hover readout sin colisiones, fix de sincronización zoom/URL |
| **Invariantes protegidos** | `/api/live/*`, `lib/types.ts`, `lib/whatif_math.ts`, `lib/solar_math.ts`, `lib/data_client.ts` | **Sin cambios** (bitemporalidad `T_v`/`T_k`, no-lookahead, `337` ROIs, `294` arcos, `20` sats, `735` cables, `180` hazards, `requestRenderMode: true`, terminador `>=60s`, oclusión real) |
