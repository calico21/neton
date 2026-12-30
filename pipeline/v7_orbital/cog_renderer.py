"""Browser-ready compressed WebP overlay renderer for Neton v7 EO chips.

Produces compact, crisp RGB true-color, SWIR false-color, bitemporal diff,
Sentinel-1 VV backscatter, and mask overlays while maintaining strict cloud
honesty (never interpolating or brightening away clouds).
"""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageDraw

FloatArray = NDArray[np.floating[Any]]
BoolArray = NDArray[np.bool_]


def _percentile_stretch(
    band: FloatArray,
    *,
    valid_mask: BoolArray | None = None,
    p_low: float = 2.0,
    p_high: float = 98.0,
    fallback_low: float = 0.02,
    fallback_high: float = 0.35,
) -> NDArray[np.uint8]:
    """Scale a reflectance band to uint8 using robust valid-pixel percentiles."""
    arr = np.asarray(band, dtype=np.float32)
    mask = np.isfinite(arr)
    if valid_mask is not None:
        mask = mask & valid_mask

    if int(np.count_nonzero(mask)) < 64:
        lo, hi = fallback_low, fallback_high
    else:
        vals = arr[mask]
        lo = float(np.percentile(vals, p_low))
        hi = float(np.percentile(vals, p_high))
        if not np.isfinite(lo) or not np.isfinite(hi) or (hi - lo) < 1e-4:
            lo, hi = fallback_low, fallback_high

    scaled = np.clip((arr - lo) / max(hi - lo, 1e-5), 0.0, 1.0)
    # Gentle sRGB-like lift (gamma 1/1.2) without erasing cloud saturation.
    lifted = np.power(scaled, 1.0 / 1.2)
    out: NDArray[np.uint8] = np.clip(np.round(lifted * 255.0), 0, 255).astype(np.uint8)
    if valid_mask is not None:
        out[~mask] = 0
    return out


def _encode_webp(image: Image.Image, quality: int = 82) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="WEBP", quality=quality, method=4)
    return buf.getvalue()


def _apply_occlusion_veil(rgb: NDArray[np.uint8]) -> NDArray[np.uint8]:
    """Overlay a subtle diagonal hatch marking optical cloud occlusion honestly."""
    h, w, _ = rgb.shape
    out = rgb.astype(np.float32)
    # Desaturate slightly toward cool slate while keeping real underlying imagery visible.
    lum = (0.299 * out[..., 0] + 0.587 * out[..., 1] + 0.114 * out[..., 2])[..., None]
    out = out * 0.65 + lum * 0.35
    yy, xx = np.indices((h, w))
    stripe = ((xx + yy) % 16) < 2
    out[stripe] = out[stripe] * 0.55 + np.array([148.0, 163.0, 184.0], dtype=np.float32) * 0.45
    veil: NDArray[np.uint8] = np.clip(np.round(out), 0, 255).astype(np.uint8)
    return veil


def render_rgb_webp(
    red: FloatArray,
    green: FloatArray,
    blue: FloatArray,
    *,
    valid_mask: BoolArray | None = None,
    quality: int = 82,
    saturation: float = 0.92,
) -> bytes:
    """Render true-color RGB surface reflectance (0..1) into calibrated WebP.

    Uses a physical zero black-point (`lo = 0.0`) with a gentle clamped upper
    shoulder (`p99` in `[0.34, 0.85]`) so bright arid scenes (e.g. Atacama /
    Escondida) never clip the blue channel to zero or turn overly orange, while
    clouds stay naturally white.
    """
    if red.shape != green.shape or red.shape != blue.shape:
        raise ValueError(f"RGB band shape mismatch: {red.shape}, {green.shape}, {blue.shape}")
    stack = np.stack([red, green, blue], axis=-1).astype(np.float32)
    mask = np.all(np.isfinite(stack), axis=-1)
    if valid_mask is not None:
        mask = mask & valid_mask

    lo = 0.0
    if int(np.count_nonzero(mask)) < 64:
        hi = 0.36
    else:
        vals = stack[mask]
        hi = float(np.clip(np.percentile(vals, 99.0), 0.34, 0.85))

    norm = np.clip((stack - lo) / max(hi - lo, 1e-5), 0.0, 1.0)
    # Gentle sRGB-like lift without destroying desert color neutrality.
    gamma = np.power(norm, 1.0 / 1.45)
    if 0.0 <= saturation < 1.0:
        lum = (0.299 * gamma[..., 0] + 0.587 * gamma[..., 1] + 0.114 * gamma[..., 2])[..., None]
        gamma = np.clip(lum + (gamma - lum) * saturation, 0.0, 1.0)
    rgb = np.clip(np.round(gamma * 255.0), 0, 255).astype(np.uint8)
    if valid_mask is not None:
        rgb[~mask] = 0
    return _encode_webp(Image.fromarray(rgb, mode="RGB"), quality=quality)


def render_swir_webp(
    swir2: FloatArray,
    swir1: FloatArray,
    nir: FloatArray,
    *,
    valid_mask: BoolArray | None = None,
    quality: int = 82,
) -> bytes:
    """Render false-color SWIR composite (R=B12, G=B11, B=B08) into WebP."""
    if swir2.shape != swir1.shape or swir2.shape != nir.shape:
        raise ValueError(f"SWIR band shape mismatch: {swir2.shape}, {swir1.shape}, {nir.shape}")
    r = _percentile_stretch(swir2, valid_mask=valid_mask, fallback_low=0.02, fallback_high=0.45)
    g = _percentile_stretch(swir1, valid_mask=valid_mask, fallback_low=0.02, fallback_high=0.45)
    b = _percentile_stretch(nir, valid_mask=valid_mask, fallback_low=0.02, fallback_high=0.45)
    rgb = np.stack([r, g, b], axis=-1)
    return _encode_webp(Image.fromarray(rgb, mode="RGB"), quality=quality)


def render_diff_webp(
    rgb_prev: FloatArray,
    rgb_curr: FloatArray,
    *,
    occluded: bool = False,
    valid_mask: BoolArray | None = None,
    quality: int = 82,
) -> bytes:
    """Render signed bitemporal spectral change overlay (blue=drop, amber/red=rise)."""
    if rgb_prev.shape != rgb_curr.shape:
        raise ValueError(f"Diff input shape mismatch: {rgb_prev.shape} vs {rgb_curr.shape}")
    if rgb_prev.ndim != 3 or rgb_prev.shape[2] != 3:
        raise ValueError(f"Expected HxWx3 RGB stacks, got {rgb_prev.shape}")

    lum_prev = 0.299 * rgb_prev[..., 0] + 0.587 * rgb_prev[..., 1] + 0.114 * rgb_prev[..., 2]
    lum_curr = 0.299 * rgb_curr[..., 0] + 0.587 * rgb_curr[..., 1] + 0.114 * rgb_curr[..., 2]
    delta = np.nan_to_num(lum_curr - lum_prev, nan=0.0, posinf=0.0, neginf=0.0)
    l2_mag = np.linalg.norm(
        np.nan_to_num(rgb_curr - rgb_prev, nan=0.0, posinf=0.0, neginf=0.0), axis=-1
    )

    # Dark slate base luminance from current scene for spatial orientation.
    base = np.clip(lum_curr / 0.40, 0.0, 1.0)
    base_u8 = np.clip(np.round(base * 95.0 + 18.0), 0, 255).astype(np.float32)
    out = np.stack([base_u8 * 0.9, base_u8 * 0.95, base_u8 * 1.05], axis=-1)

    if not occluded:
        norm_mag = np.clip((l2_mag - 0.08) / 0.28, 0.0, 1.0)
        pos = (delta >= 0.0) & (norm_mag > 0.0)
        neg = (delta < 0.0) & (norm_mag > 0.0)
        if valid_mask is not None:
            pos = pos & valid_mask
            neg = neg & valid_mask
        # Warm amber/red for brightness/structure gain.
        pos_w = norm_mag[pos][..., None]
        out[pos] = out[pos] * (1.0 - pos_w) + np.array([249.0, 115.0, 22.0]) * pos_w
        # Cool cyan/blue for brightness/water gain or removal.
        neg_w = norm_mag[neg][..., None]
        out[neg] = out[neg] * (1.0 - neg_w) + np.array([14.0, 165.0, 233.0]) * neg_w

    rgb = np.clip(np.round(out), 0, 255).astype(np.uint8)
    if occluded:
        rgb = _apply_occlusion_veil(rgb)
    return _encode_webp(Image.fromarray(rgb, mode="RGB"), quality=quality)


def render_sar_vv_webp(
    vv_db: FloatArray,
    *,
    detections: list[dict[str, Any]] | None = None,
    vmin_db: float = -25.0,
    vmax_db: float = 0.0,
    quality: int = 82,
) -> bytes:
    """Render Sentinel-1 C-band VV backscatter (dB) with optional CFAR reticles."""
    arr = np.asarray(vv_db, dtype=np.float32)
    valid = np.isfinite(arr)
    norm = np.clip((np.nan_to_num(arr, nan=vmin_db) - vmin_db) / max(vmax_db - vmin_db, 1e-5), 0, 1)
    # Cool graphite radar ramp.
    gray = np.clip(np.round(norm * 255.0), 0, 255).astype(np.uint8)
    r = np.clip(gray.astype(np.float32) * 0.92, 0, 255).astype(np.uint8)
    g = np.clip(gray.astype(np.float32) * 0.98, 0, 255).astype(np.uint8)
    b = np.clip(gray.astype(np.float32) * 1.06, 0, 255).astype(np.uint8)
    rgb = np.stack([r, g, b], axis=-1)
    rgb[~valid] = 0

    img = Image.fromarray(rgb, mode="RGB")
    if detections:
        draw = ImageDraw.Draw(img)
        for det in detections:
            row = det.get("row")
            col = det.get("col")
            if isinstance(row, (int, float)) and isinstance(col, (int, float)):
                cx, cy = round(float(col)), round(float(row))
                is_dark = bool(det.get("dark_ship", False))
                color = (244, 63, 94) if is_dark else (34, 211, 238)
                draw.ellipse((cx - 4, cy - 4, cx + 4, cy + 4), outline=color, width=1)
    return _encode_webp(img, quality=quality)


def render_sar_diff_webp(
    vv_prev_db: FloatArray,
    vv_curr_db: FloatArray,
    *,
    clip_db: float = 8.0,
    quality: int = 82,
) -> bytes:
    """Render geometry-matched SAR delta-sigma0 (dB) overlay."""
    if vv_prev_db.shape != vv_curr_db.shape:
        raise ValueError(f"SAR diff shape mismatch: {vv_prev_db.shape} vs {vv_curr_db.shape}")
    delta = np.nan_to_num(vv_curr_db - vv_prev_db, nan=0.0, posinf=0.0, neginf=0.0)
    norm = np.clip(delta / max(clip_db, 1e-4), -1.0, 1.0)
    base = np.full(delta.shape, 28.0, dtype=np.float32)
    out = np.stack([base, base, base * 1.15], axis=-1)
    pos = np.clip(norm, 0.0, 1.0)[..., None]
    neg = np.clip(-norm, 0.0, 1.0)[..., None]
    out = out + pos * np.array([245.0, 110.0, 40.0]) + neg * np.array([20.0, 165.0, 235.0])
    rgb = np.clip(np.round(out), 0, 255).astype(np.uint8)
    return _encode_webp(Image.fromarray(rgb, mode="RGB"), quality=quality)


def render_mask_webp(
    mask: BoolArray,
    *,
    color_rgb: tuple[int, int, int] = (56, 189, 248),
    alpha: int = 165,
    quality: int = 82,
) -> bytes:
    """Render a boolean mask as a transparent RGBA WebP overlay."""
    h, w = mask.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[mask, 0] = color_rgb[0]
    rgba[mask, 1] = color_rgb[1]
    rgba[mask, 2] = color_rgb[2]
    rgba[mask, 3] = int(np.clip(alpha, 0, 255))
    return _encode_webp(Image.fromarray(rgba, mode="RGBA"), quality=quality)


def save_webp_with_sha256(path: Path, data: bytes) -> str:
    """Write WebP bytes atomically and return SHA-256 hex digest."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return hashlib.sha256(data).hexdigest()
