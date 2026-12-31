"use client";

import { useEffect, useRef } from "react";

/** Deterministic PRNG (Mulberry32) so the starfield renders identically every session. */
function createRng(seed: number) {
  let a = seed >>> 0;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function hash2D(ix: number, iy: number): number {
  let n = Math.imul(ix, 374761393) + Math.imul(iy, 668265263);
  n = (n ^ (n >>> 13)) | 0;
  n = Math.imul(n, 1274126177);
  return ((n ^ (n >>> 16)) >>> 0) / 4294967296;
}

function valueNoise2D(x: number, y: number): number {
  const ix = Math.floor(x);
  const iy = Math.floor(y);
  const fx = x - ix;
  const fy = y - iy;
  const ux = fx * fx * (3 - 2 * fx);
  const uy = fy * fy * (3 - 2 * fy);
  const a = hash2D(ix, iy);
  const b = hash2D(ix + 1, iy);
  const c = hash2D(ix, iy + 1);
  const d = hash2D(ix + 1, iy + 1);
  return a + (b - a) * ux + (c - a) * uy + (a - b - c + d) * ux * uy;
}

function fbm(x: number, y: number, octaves = 5): number {
  let sum = 0;
  let amp = 0.5;
  let freq = 1;
  let norm = 0;
  for (let i = 0; i < octaves; i++) {
    sum += valueNoise2D(x * freq, y * freq) * amp;
    norm += amp;
    amp *= 0.52;
    freq *= 2.04;
  }
  return sum / norm;
}

/**
 * Photorealistic deep-space astrophotography backdrop rendered ONCE on mount
 * into a static <canvas> under the transparent Cesium WebGL canvas.
 * Zero requestAnimationFrame loops, zero external images, zero public/ weight.
 */
export function StarfieldBackdrop() {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const W = 2048;
    const H = 1152;
    canvas.width = W;
    canvas.height = H;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    // 1. Abyssal deep-space gradient (#030508 -> #070B12)
    const bgGrad = ctx.createRadialGradient(W * 0.5, H * 0.5, W * 0.08, W * 0.5, H * 0.5, W * 0.72);
    bgGrad.addColorStop(0, "#05080d");
    bgGrad.addColorStop(0.55, "#06090f");
    bgGrad.addColorStop(1, "#030508");
    ctx.fillStyle = bgGrad;
    ctx.fillRect(0, 0, W, H);

    // 2. Diagonal Milky Way FBM nebula + dark dust rifts (computed at 256x144 then smoothed)
    const NW = 256;
    const NH = 144;
    const nebCanvas = document.createElement("canvas");
    nebCanvas.width = NW;
    nebCanvas.height = NH;
    const nctx = nebCanvas.getContext("2d");
    if (nctx) {
      const img = nctx.createImageData(NW, NH);
      const data = img.data;
      const angle = (-32 * Math.PI) / 180; // bottom-left -> top-right
      const cosA = Math.cos(angle);
      const sinA = Math.sin(angle);

      for (let y = 0; y < NH; y++) {
        for (let x = 0; x < NW; x++) {
          const nx = x / NW - 0.5;
          const ny = y / NH - 0.5;
          // Rotate into galactic coordinates
          const gx = nx * cosA - ny * sinA;
          const gy = nx * sinA + ny * cosA;

          // Band envelope + gentle core bulge
          const bandProfile = Math.exp(-(gy * gy) / (2 * 0.145 * 0.145));
          const coreBulge = Math.exp(-((gx - 0.12) * (gx - 0.12)) / (2 * 0.32 * 0.32)) *
            Math.exp(-(gy * gy) / (2 * 0.11 * 0.11));

          // Multi-octave FBM nebulosity
          const n1 = fbm(gx * 5.2 + 12.7, gy * 8.5 + 3.1, 5);
          const n2 = fbm(gx * 11.4 + 41.2, gy * 13.2 + 19.7, 4);

          // Dark dust rift carving organic lanes through the center of the band
          const riftNoise = fbm(gx * 6.8 + 8.3, gy * 16.0 + 27.4, 4);
          const riftMask = Math.exp(-(gy * gy) / (2 * 0.048 * 0.048));
          const dust = Math.max(0.22, 1.0 - riftMask * Math.max(0, (riftNoise - 0.34) * 1.45));

          // Subtle center vignette around the globe so Earth's limb integrates cleanly
          const distCenter = Math.hypot(nx * 1.18, ny * 1.5);
          const centerAtten = Math.min(1, Math.max(0.45, (distCenter - 0.18) / 0.42));

          const density =
            bandProfile * (0.28 + n1 * 0.72) * (0.65 + n2 * 0.35) * dust * centerAtten;
          const coreMix = Math.min(1, coreBulge * 1.15 * dust);

          // Cool slate-silver outer nebula + ultra-desaturated warm ivory-amber core whisper
          const r = 138 * (1 - coreMix) + 210 * coreMix;
          const g = 152 * (1 - coreMix) + 198 * coreMix;
          const b = 178 * (1 - coreMix) + 178 * coreMix;
          const alpha = Math.min(0.24, Math.max(0, density * 0.21 + coreBulge * 0.045 * centerAtten));

          const idx = (y * NW + x) * 4;
          data[idx] = Math.round(r);
          data[idx + 1] = Math.round(g);
          data[idx + 2] = Math.round(b);
          data[idx + 3] = Math.round(alpha * 255);
        }
      }
      nctx.putImageData(img, 0, 0);
      ctx.save();
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = "high";
      ctx.filter = "blur(8px)";
      ctx.drawImage(nebCanvas, 0, 0, W, H);
      ctx.filter = "none";
      ctx.restore();
    }

    // 3. Multi-scale power-law stars (~5,200 stars concentrated along the Milky Way)
    const rng = createRng(20261231);
    const angle = (-32 * Math.PI) / 180;
    const cosA = Math.cos(angle);
    const sinA = Math.sin(angle);
    const invCos = Math.cos(-angle);
    const invSin = Math.sin(-angle);

    const pickStarColor = (temp: number): [number, number, number] => {
      if (temp < 0.22) return [201, 219, 255]; // pale blue-white #C9DBFF
      if (temp > 0.78) return [245, 226, 196]; // warm cream #F5E2C4
      return [255, 255, 255]; // pure white
    };

    const TOTAL_STARS = 5200;
    for (let i = 0; i < TOTAL_STARS; i++) {
      let sx: number;
      let sy: number;
      // 52% concentrated inside the diagonal Milky Way band
      if (rng() < 0.52) {
        const u = rng() * 1.4 - 0.7;
        // Gaussian spread around galactic equator
        const g1 = rng() || 1e-6;
        const g2 = rng();
        const gauss = Math.sqrt(-2 * Math.log(g1)) * Math.cos(2 * Math.PI * g2);
        const v = gauss * 0.14;
        const nx = u * invCos - v * invSin;
        const ny = u * invSin + v * invCos;
        sx = (nx + 0.5) * W;
        sy = (ny + 0.5) * H;
        if (sx < 0 || sx >= W || sy < 0 || sy >= H) continue;
      } else {
        sx = rng() * W;
        sy = rng() * H;
      }

      // Distance from galactic plane modulates brightness slightly
      const nx = sx / W - 0.5;
      const ny = sy / H - 0.5;
      const gy = nx * sinA + ny * cosA;
      const inBand = Math.exp(-(gy * gy) / (2 * 0.18 * 0.18));

      // Power-law magnitude distribution
      const magRoll = rng();
      const [cr, cg, cb] = pickStarColor(rng());

      if (magRoll > 0.993) {
        // ~36 featured stars with subtle soft radial halo (4-8px)
        const r = 1.25 + rng() * 0.55;
        const haloR = 4.5 + rng() * 4.5;
        const grad = ctx.createRadialGradient(sx, sy, 0, sx, sy, haloR);
        grad.addColorStop(0, `rgba(${cr},${cg},${cb},0.92)`);
        grad.addColorStop(0.25, `rgba(${cr},${cg},${cb},0.28)`);
        grad.addColorStop(1, `rgba(${cr},${cg},${cb},0)`);
        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.arc(sx, sy, haloR, 0, Math.PI * 2);
        ctx.fill();

        ctx.fillStyle = `rgba(${cr},${cg},${cb},0.98)`;
        ctx.beginPath();
        ctx.arc(sx, sy, r, 0, Math.PI * 2);
        ctx.fill();
      } else if (magRoll > 0.9) {
        // Medium stars (1.0-1.45px)
        const r = 0.85 + rng() * 0.5;
        const a = 0.42 + rng() * 0.36 + inBand * 0.1;
        ctx.fillStyle = `rgba(${cr},${cg},${cb},${Math.min(0.9, a).toFixed(3)})`;
        ctx.beginPath();
        ctx.arc(sx, sy, r, 0, Math.PI * 2);
        ctx.fill();
      } else {
        // Dense faint micro-stars (0.45-0.9px)
        const s = 0.55 + rng() * 0.55;
        const a = 0.14 + Math.pow(rng(), 1.8) * 0.44 + inBand * 0.08;
        ctx.fillStyle = `rgba(${cr},${cg},${cb},${Math.min(0.75, a).toFixed(3)})`;
        ctx.fillRect(sx, sy, s, s);
      }
    }

    // 4. Subtle edge vignette framing the deep space backdrop
    const vig = ctx.createRadialGradient(W * 0.5, H * 0.5, W * 0.25, W * 0.5, H * 0.5, W * 0.68);
    vig.addColorStop(0, "rgba(3,5,8,0)");
    vig.addColorStop(1, "rgba(2,3,6,0.45)");
    ctx.fillStyle = vig;
    ctx.fillRect(0, 0, W, H);
  }, []);

  return (
    <canvas
      ref={canvasRef}
      aria-hidden="true"
      className="pointer-events-none fixed inset-0 z-0 h-full w-full object-cover"
      style={{ backgroundColor: "#030508" }}
    />
  );
}
