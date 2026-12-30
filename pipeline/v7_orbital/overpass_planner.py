"""72-hour SGP4 overpass planner with Open-Meteo cloud-cover gating.

Uses vectorized WGS-84 topocentric elevation screening at 60 s steps followed
by bisection (AOS/LOS) and golden-section (TCA) refinement to ~1 s precision,
then joins each pass TCA against batched Open-Meteo hourly `cloud_cover`
forecasts to select optical vs. SAR/TROPOMI observation modality.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx
import numpy as np
from numpy.typing import NDArray
from sgp4.api import Satrec

from pipeline.v7_orbital.contracts import (
    FeedStatus,
    OverpassEvent,
    PassesPayload,
    RoiDefinition,
    TleRecord,
    TlesPayload,
    parse_utc,
)
from pipeline.v7_orbital.tle_propagator import (
    USER_AGENT,
    WGS84_A_KM,
    WGS84_E2,
    build_satrec,
    compute_pass_direction,
    propagate_ecef_km,
)

OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
WEATHER_CHUNK_SIZE = 15
CLOUD_OCCLUSION_THRESHOLD_PCT = 40.0

RecommendedModality = Literal["OPTICAL_OK", "FORCE_SAR_S5P", "THERMAL_NIGHT_OK", "UNKNOWN"]
_PassCandidate = tuple[str, datetime, datetime, datetime, float, TleRecord, Satrec]


def _roi_ecef_and_up(rois: list[RoiDefinition]) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Return WGS-84 ECEF positions (M, 3) km and local unit Up vectors (M, 3)."""
    n = len(rois)
    ecef = np.empty((n, 3), dtype=np.float64)
    up = np.empty((n, 3), dtype=np.float64)
    for i, roi in enumerate(rois):
        lat_rad = math.radians(roi.lat)
        lon_rad = math.radians(roi.lon)
        sin_lat = math.sin(lat_rad)
        cos_lat = math.cos(lat_rad)
        sin_lon = math.sin(lon_rad)
        cos_lon = math.cos(lon_rad)
        radius = WGS84_A_KM / math.sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
        ecef[i, 0] = radius * cos_lat * cos_lon
        ecef[i, 1] = radius * cos_lat * sin_lon
        ecef[i, 2] = radius * (1.0 - WGS84_E2) * sin_lat
        up[i, 0] = cos_lat * cos_lon
        up[i, 1] = cos_lat * sin_lon
        up[i, 2] = sin_lat
    return ecef, up


def _elevation_deg_single(
    sat: Satrec,
    dt_utc: datetime,
    roi_ecef: NDArray[np.float64],
    roi_up: NDArray[np.float64],
) -> float:
    x, y, z = propagate_ecef_km(sat, dt_utc)
    dx = x - float(roi_ecef[0])
    dy = y - float(roi_ecef[1])
    dz = z - float(roi_ecef[2])
    rng = math.sqrt(dx * dx + dy * dy + dz * dz)
    if rng < 1e-9:
        return 90.0
    dot = dx * float(roi_up[0]) + dy * float(roi_up[1]) + dz * float(roi_up[2])
    ratio = max(-1.0, min(1.0, dot / rng))
    return math.degrees(math.asin(ratio))


def _refine_horizon_crossing(
    sat: Satrec,
    t_low: datetime,
    t_high: datetime,
    min_elev_deg: float,
    roi_ecef: NDArray[np.float64],
    roi_up: NDArray[np.float64],
    *,
    rising: bool,
) -> datetime:
    """Bisect a horizon crossing between t_low and t_high to ~1 s precision."""
    lo = t_low
    hi = t_high
    for _ in range(7):
        if (hi - lo).total_seconds() <= 1.0:
            break
        mid = lo + (hi - lo) / 2
        elev = _elevation_deg_single(sat, mid, roi_ecef, roi_up)
        if rising:
            if elev >= min_elev_deg:
                hi = mid
            else:
                lo = mid
        elif elev >= min_elev_deg:
            lo = mid
        else:
            hi = mid
    return hi if rising else lo


def _refine_tca(
    sat: Satrec,
    t_start: datetime,
    t_end: datetime,
    roi_ecef: NDArray[np.float64],
    roi_up: NDArray[np.float64],
) -> tuple[datetime, float]:
    """Golden-section search for peak elevation time and angle to ~1 s precision."""
    inv_phi = (math.sqrt(5.0) - 1.0) / 2.0
    a = t_start
    b = t_end
    span_s = (b - a).total_seconds()
    if span_s <= 1.0:
        elev_a = _elevation_deg_single(sat, a, roi_ecef, roi_up)
        elev_b = _elevation_deg_single(sat, b, roi_ecef, roi_up)
        return (a, elev_a) if elev_a >= elev_b else (b, elev_b)

    c = b - timedelta(seconds=inv_phi * span_s)
    d = a + timedelta(seconds=inv_phi * span_s)
    fc = _elevation_deg_single(sat, c, roi_ecef, roi_up)
    fd = _elevation_deg_single(sat, d, roi_ecef, roi_up)

    for _ in range(16):
        if (b - a).total_seconds() <= 1.0:
            break
        if fc < fd:
            a = c
            c = d
            fc = fd
            d = a + timedelta(seconds=inv_phi * (b - a).total_seconds())
            fd = _elevation_deg_single(sat, d, roi_ecef, roi_up)
        else:
            b = d
            d = c
            fd = fc
            c = b - timedelta(seconds=inv_phi * (b - a).total_seconds())
            fc = _elevation_deg_single(sat, c, roi_ecef, roi_up)

    mid = a + (b - a) / 2
    elev_mid = _elevation_deg_single(sat, mid, roi_ecef, roi_up)
    if fc >= fd and fc >= elev_mid:
        return c, fc
    if fd >= elev_mid:
        return d, fd
    return mid, elev_mid


def _fetch_cloud_forecasts(
    rois: list[RoiDefinition],
    *,
    forecast_days: int,
    timeout_s: float,
) -> tuple[dict[str, dict[datetime, float]], FeedStatus]:
    """Fetch hourly cloud_cover (%) from Open-Meteo in polite batched chunks."""
    if not rois:
        return {}, "OK"

    forecasts: dict[str, dict[datetime, float]] = {}
    failed_chunks = 0
    timeout = httpx.Timeout(timeout_s, connect=min(10.0, timeout_s))

    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
        follow_redirects=True,
    ) as client:
        for start in range(0, len(rois), WEATHER_CHUNK_SIZE):
            chunk = rois[start : start + WEATHER_CHUNK_SIZE]
            lats = ",".join(f"{r.lat:.4f}" for r in chunk)
            lons = ",".join(f"{r.lon:.4f}" for r in chunk)
            try:
                resp = client.get(
                    OPEN_METEO_FORECAST_URL,
                    params={
                        "latitude": lats,
                        "longitude": lons,
                        "hourly": "cloud_cover",
                        "forecast_days": str(forecast_days),
                        "timezone": "UTC",
                    },
                )
                if resp.status_code != 200:
                    failed_chunks += 1
                    continue
                payload = resp.json()
            except Exception:
                failed_chunks += 1
                continue

            entries: list[dict[str, object]]
            if isinstance(payload, list):
                entries = [item for item in payload if isinstance(item, dict)]
            elif isinstance(payload, dict):
                entries = [payload]
            else:
                failed_chunks += 1
                continue

            if len(entries) != len(chunk):
                failed_chunks += 1
                continue

            for roi, entry in zip(chunk, entries, strict=True):
                hourly = entry.get("hourly")
                if not isinstance(hourly, dict):
                    continue
                times = hourly.get("time")
                clouds = hourly.get("cloud_cover")
                if not isinstance(times, list) or not isinstance(clouds, list):
                    continue
                series: dict[datetime, float] = {}
                for ts_raw, val_raw in zip(times, clouds, strict=False):
                    if not isinstance(ts_raw, str) or val_raw is None:
                        continue
                    try:
                        ts = datetime.fromisoformat(ts_raw)
                        ts = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
                        cloud_pct = max(0.0, min(100.0, float(val_raw)))
                    except (TypeError, ValueError):
                        continue
                    series[ts] = cloud_pct
                if series:
                    forecasts[roi.roi_id] = series

    if failed_chunks == 0 and len(forecasts) == len(rois):
        return forecasts, "OK"
    return forecasts, "DEGRADED"


def _nearest_cloud_cover(
    series: dict[datetime, float] | None,
    tca_utc: datetime,
) -> float | None:
    if not series:
        return None
    # Open-Meteo hourly stamps are aligned to top-of-hour UTC
    rounded_down = tca_utc.replace(minute=0, second=0, microsecond=0)
    rounded_up = rounded_down + timedelta(hours=1)
    candidates = [rounded_down, rounded_up]
    best_ts: datetime | None = None
    best_delta = float("inf")
    for cand in candidates:
        if cand in series:
            delta = abs((tca_utc - cand).total_seconds())
            if delta < best_delta:
                best_delta = delta
                best_ts = cand
    if best_ts is not None:
        return round(series[best_ts], 1)

    # Fallback scan if timestamps are not strictly on the hour
    nearest_key = min(series.keys(), key=lambda ts: abs((tca_utc - ts).total_seconds()))
    if abs((tca_utc - nearest_key).total_seconds()) <= 5400.0:
        return round(series[nearest_key], 1)
    return None


def _recommend_modality(
    sensor_class: str,
    cloud_cover_pct: float | None,
) -> RecommendedModality:
    if cloud_cover_pct is None:
        return "UNKNOWN"
    if sensor_class == "VIIRS_THERMAL":
        if cloud_cover_pct <= CLOUD_OCCLUSION_THRESHOLD_PCT:
            return "THERMAL_NIGHT_OK"
        return "FORCE_SAR_S5P"
    if sensor_class in {"OPTICAL_MSI", "THERMAL_TIRS"}:
        return "FORCE_SAR_S5P" if cloud_cover_pct > CLOUD_OCCLUSION_THRESHOLD_PCT else "OPTICAL_OK"
    # SAR_C / ATMOS_TROPOMI penetrate clouds; flag FORCE_SAR_S5P when cloud > 40%
    return "FORCE_SAR_S5P" if cloud_cover_pct > CLOUD_OCCLUSION_THRESHOLD_PCT else "OPTICAL_OK"


def _detect_passes_for_satellite(
    tle: TleRecord,
    time_grid: list[datetime],
    roi_ecef: NDArray[np.float64],
    roi_up: NDArray[np.float64],
    rois: list[RoiDefinition],
    min_elevation_deg: float,
) -> list[_PassCandidate]:
    """Screen one satellite over `time_grid` against all ROIs and refine passes."""
    sat = build_satrec(tle.line1, tle.line2)
    n_steps = len(time_grid)
    sat_ecef = np.empty((n_steps, 3), dtype=np.float64)
    valid = np.ones(n_steps, dtype=bool)

    for i, t in enumerate(time_grid):
        try:
            x, y, z = propagate_ecef_km(sat, t)
            sat_ecef[i, 0] = x
            sat_ecef[i, 1] = y
            sat_ecef[i, 2] = z
        except RuntimeError:
            sat_ecef[i, :] = 0.0
            valid[i] = False

    if not np.any(valid):
        return []

    diff = sat_ecef[:, None, :] - roi_ecef[None, :, :]  # (N, M, 3)
    ranges = np.linalg.norm(diff, axis=2)  # (N, M)
    up_proj = np.einsum("nmc,mc->nm", diff, roi_up)  # (N, M)
    safe_ranges = np.where(ranges > 1e-9, ranges, 1.0)
    sin_elev = np.clip(up_proj / safe_ranges, -1.0, 1.0)
    elev_deg = np.degrees(np.arcsin(sin_elev))
    elev_deg[~valid, :] = -90.0

    above = elev_deg >= min_elevation_deg
    found: list[_PassCandidate] = []
    t_min = time_grid[0]
    t_max = time_grid[-1]

    for roi_idx, roi in enumerate(rois):
        col = above[:, roi_idx]
        if not np.any(col):
            continue
        padded = np.concatenate(([False], col, [False]))
        transitions = np.diff(padded.astype(np.int8))
        starts = np.nonzero(transitions == 1)[0]
        ends = np.nonzero(transitions == -1)[0] - 1

        for s_i, e_i in zip(starts.tolist(), ends.tolist(), strict=True):
            if s_i == 0:
                aos_dt = t_min
            else:
                aos_dt = _refine_horizon_crossing(
                    sat,
                    time_grid[s_i - 1],
                    time_grid[s_i],
                    min_elevation_deg,
                    roi_ecef[roi_idx],
                    roi_up[roi_idx],
                    rising=True,
                )

            if e_i == n_steps - 1:
                los_dt = t_max
            else:
                los_dt = _refine_horizon_crossing(
                    sat,
                    time_grid[e_i],
                    time_grid[e_i + 1],
                    min_elevation_deg,
                    roi_ecef[roi_idx],
                    roi_up[roi_idx],
                    rising=False,
                )

            window_slice = elev_deg[s_i : e_i + 1, roi_idx]
            peak_offset = int(np.argmax(window_slice))
            peak_idx = s_i + peak_offset
            search_lo = max(aos_dt, time_grid[peak_idx] - timedelta(seconds=60))
            search_hi = min(los_dt, time_grid[peak_idx] + timedelta(seconds=60))
            tca_dt, max_elev = _refine_tca(
                sat,
                search_lo,
                search_hi,
                roi_ecef[roi_idx],
                roi_up[roi_idx],
            )
            found.append((roi.roi_id, aos_dt, tca_dt, los_dt, max_elev, tle, sat))

    return found


def build_passes_payload(
    tles: TlesPayload,
    rois: list[RoiDefinition],
    *,
    now_utc: datetime | None = None,
    horizon_hours: int = 72,
    fetch_weather: bool = True,
    min_elevation_deg: float = 15.0,
    max_passes_per_roi: int = 6,
    timeout_s: float = 15.0,
) -> PassesPayload:
    """Compute upcoming SGP4 overpasses and Open-Meteo cloud recommendations."""
    now = now_utc.astimezone(UTC) if now_utc is not None else datetime.now(UTC)
    if not rois or not tles.satellites:
        weather_status: FeedStatus = "OK" if fetch_weather else "OFFLINE_FALLBACK"
        return PassesPayload(
            generated_at_utc=now.isoformat(),
            horizon_hours=horizon_hours,
            weather_status=weather_status,
            passes=[],
            next_pass_by_roi={},
        )

    step_s = 60
    total_steps = int((horizon_hours * 3600) // step_s) + 1
    time_grid = [now + timedelta(seconds=i * step_s) for i in range(total_steps)]
    roi_ecef, roi_up = _roi_ecef_and_up(rois)

    candidates_by_roi: dict[str, list[_PassCandidate]] = {r.roi_id: [] for r in rois}
    for tle in tles.satellites:
        sat_passes = _detect_passes_for_satellite(
            tle, time_grid, roi_ecef, roi_up, rois, min_elevation_deg
        )
        for item in sat_passes:
            candidates_by_roi[item[0]].append(item)

    weather_series: dict[str, dict[datetime, float]] = {}
    if fetch_weather:
        forecast_days = max(1, min(16, math.ceil(horizon_hours / 24.0) + 1))
        weather_series, weather_status = _fetch_cloud_forecasts(
            rois, forecast_days=forecast_days, timeout_s=timeout_s
        )
    else:
        weather_status = "OFFLINE_FALLBACK"

    all_passes: list[OverpassEvent] = []
    next_pass_by_roi: dict[str, OverpassEvent] = {}

    for roi in rois:
        roi_items = sorted(candidates_by_roi[roi.roi_id], key=lambda x: x[2])[:max_passes_per_roi]
        series = weather_series.get(roi.roi_id)
        for idx, (roi_id, aos_dt, tca_dt, los_dt, max_elev, tle, sat) in enumerate(roi_items):
            try:
                direction = compute_pass_direction(sat, tca_dt)
            except RuntimeError:
                direction = tle.pass_direction_now
            cloud_pct = _nearest_cloud_cover(series, tca_dt) if fetch_weather else None
            modality = _recommend_modality(tle.sensor_class, cloud_pct)
            pass_id = f"pass_{roi_id}_{tle.norad_id}_{tca_dt.strftime('%Y%m%dT%H%M%SZ')}"
            event = OverpassEvent(
                pass_id=pass_id,
                roi_id=roi_id,
                norad_id=tle.norad_id,
                satellite_name=tle.name,
                sensor_class=tle.sensor_class,
                aos_utc=aos_dt.isoformat(),
                tca_utc=tca_dt.isoformat(),
                los_utc=los_dt.isoformat(),
                max_elevation_deg=round(max_elev, 2),
                pass_direction=direction,
                cloud_cover_forecast_pct=cloud_pct,
                recommended_modality=modality,
                weather_source="open-meteo",
            )
            all_passes.append(event)
            if idx == 0:
                next_pass_by_roi[roi_id] = event

    all_passes.sort(key=lambda ev: parse_utc(ev.tca_utc))

    return PassesPayload(
        generated_at_utc=now.isoformat(),
        horizon_hours=horizon_hours,
        weather_status=weather_status,
        passes=all_passes,
        next_pass_by_roi=next_pass_by_roi,
    )
