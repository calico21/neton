"""Single Source of Truth declarative registry for domains and signal connectors."""

from __future__ import annotations

from typing import Any

from pipeline.signals.contract import (
    Cadence,
    ConnectorSpec,
    DomainId,
    DomainSpec,
    SignalRole,
)

DOMAIN_REGISTRY: tuple[DomainSpec, ...] = (
    # --- Active Physical / Behavioral Voting Domains ---
    DomainSpec(
        domain=DomainId.AIR,
        display_name="Airspace & Aviation",
        badge="AIR",
        category="voting",
        max_votes=1,
        can_trigger_high_alert=True,
        enabled=True,
        description=(
            "Military tanker/ISR & heavy airlift surges, VIP mediation (STAND_DOWN), "
            "civil corridor avoidance, geometric NOTAM/CZIB/KICZ & Dead Man's Switch."
        ),
        planned_sources=("adsb_fi", "avio_adsb", "faa_tfr"),
    ),
    DomainSpec(
        domain=DomainId.MARITIME,
        display_name="Maritime & AIS",
        badge="MAR",
        category="voting",
        max_votes=1,
        can_trigger_high_alert=True,
        enabled=True,
        description=(
            "AIS dark gaps, slowdowns, destination anomalies, STS clustering, "
            "OFAC SDN vessels & US MARAD MSCI advisories (UKMTO 403 isolated)."
        ),
        planned_sources=("imf_portwatch", "ukmto"),
    ),
    DomainSpec(
        domain=DomainId.EW_NET,
        display_name="EW & Network Outages",
        badge="EW",
        category="voting",
        max_votes=1,
        can_trigger_high_alert=True,
        enabled=True,
        description=(
            "Kp-gated GNSS interference (GPSJam H3, Kp < 5.0 & n_obs >= 10), "
            "IODA/BGP outages, RIPEstat BGP microstructure & RIPE Atlas probes."
        ),
        planned_sources=("cloudflare_radar", "crt_sh"),
    ),
    DomainSpec(
        domain=DomainId.GEOPHYSICAL,
        display_name="Geophysical & Seismic",
        badge="GEO",
        category="voting",
        max_votes=1,
        can_trigger_high_alert=True,
        enabled=True,
        description=(
            "USGS & EMSC FDSN shallow seismic and blast anomaly screening "
            "(distinguishes natural tectonic quakes from surface/explosion events)."
        ),
        planned_sources=("emsc_fdsn", "raspberry_shake"),
    ),
    DomainSpec(
        domain=DomainId.SAR_OPTICAL,
        display_name="SAR & Optical Imagery",
        badge="SAR",
        category="voting",
        max_votes=1,
        can_trigger_high_alert=True,
        enabled=True,
        description=(
            "Optional slow-cadence Sentinel-1 GRD STAC metadata and SAR "
            "change-detection hook (CDSE OAuth optional)."
        ),
        planned_sources=("cdse_sentinel2", "sentinel1_cfar"),
    ),
    DomainSpec(
        domain=DomainId.ORBITAL,
        display_name="Orbital & Space Assets",
        badge="ORB",
        category="voting",
        max_votes=1,
        can_trigger_high_alert=False,
        enabled=True,
        description=(
            "Live CelesTrak GP element-jump maneuver screening & overpass tracking "
            "(corroborator only; historical Space-Track replay AUTH_MISSING)."
        ),
        planned_sources=("space_track",),
    ),
    DomainSpec(
        domain=DomainId.MARKETS_BEHAVIOR,
        display_name="Prediction Markets",
        badge="MKT",
        category="voting",
        max_votes=1,
        can_trigger_high_alert=False,
        enabled=True,
        description=(
            "Read-only Polymarket v2 odds trend, wallet concentration (HHI) & "
            "sibling divergence (cannot trigger physical high alert alone)."
        ),
        planned_sources=("cftc_cot", "fred_alfred"),
    ),
    # --- Optional / Auth-Gated / Planned Expansion Domains ---
    DomainSpec(
        domain=DomainId.ENERGY_THERMAL,
        display_name="Energy & Thermal",
        badge="ENG",
        category="voting",
        max_votes=1,
        can_trigger_high_alert=False,
        enabled=True,
        description=(
            "NASA FIRMS VIIRS thermal anomalies & optional CDSE Sentinel-5P NO2 "
            "(EONET natural-hazard scrubbed; capped at max_votes=1)."
        ),
        planned_sources=("entsog", "gie_agsi_alsi", "elexon_bmrs"),
    ),
    DomainSpec(
        domain=DomainId.LAND_LOGISTICS,
        display_name="Land & Logistics",
        badge="LND",
        category="planned",
        max_votes=0,
        can_trigger_high_alert=False,
        enabled=False,
        description="Privacy-safe tabular public-webcam queue counters (OPTIONAL_DISABLED).",
        planned_sources=("land_queue_cams", "deepstate"),
    ),
    DomainSpec(
        domain=DomainId.INSTITUTIONAL,
        display_name="Institutional Advisories",
        badge="INS",
        category="planned",
        max_votes=0,
        can_trigger_high_alert=False,
        enabled=False,
        description="Coordinated US State / UK FCDO travel advisories & official status pages.",
        planned_sources=("institutional_travel", "spain_exteriores", "opensanctions"),
    ),
    # --- Non-Voting / Infrastructural Roles (0 Physical Votes) ---
    DomainSpec(
        domain=DomainId.CONTEXT,
        display_name="Narrative Context",
        badge="CTX",
        category="context",
        max_votes=0,
        can_trigger_high_alert=False,
        enabled=True,
        description=(
            "GDELT anti-echo entropy/divergence & Wikimedia multilingual edit velocity. "
            "Cueing and rhetoric_score only; 0 physical votes."
        ),
        planned_sources=("reliefweb",),
    ),
    DomainSpec(
        domain=DomainId.ENVIRONMENTAL_GATE,
        display_name="Environmental Gates",
        badge="GATE",
        category="gate",
        max_votes=0,
        can_trigger_high_alert=False,
        enabled=True,
        description=(
            "Solar Kp gate, METAR/SIGMET/marine weather viability & lunar illumination "
            "scrubbing false EW_NET & AIR anomalies. 0 votes; never an alert domain."
        ),
        planned_sources=(),
    ),
)

CONNECTOR_REGISTRY: tuple[ConnectorSpec, ...] = (
    # --- AIR ---
    ConnectorSpec(
        connector_id="adsb_states",
        domain=DomainId.AIR,
        role=SignalRole.PRIMARY_VOTE,
        cadence=Cadence.FAST_2_12H,
        is_optional=False,
        enabled=True,
        min_baseline_days=7.0,
        scheduler_job="adsb_lol",
        circuit_breaker_threshold=3,
        ui_badge="AIR",
        data_source="adsb.lol + OpenSky",
        label="ADS-B Roles, VIP STAND_DOWN & Civil Density",
        silver_dataset="adsb_states",
        module_name="air",
    ),
    ConnectorSpec(
        connector_id="easa_czib",
        domain=DomainId.AIR,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.MEDIUM_6_24H,
        is_optional=False,
        enabled=True,
        min_baseline_days=0.0,
        scheduler_job=None,
        circuit_breaker_threshold=3,
        ui_badge="CZIB",
        data_source="EASA Conflict Zone Bulletins (Postgres feed_items)",
        label="EASA CZIB Advisories",
        silver_dataset=None,
        module_name="air",
    ),
    ConnectorSpec(
        connector_id="faa_kicz",
        domain=DomainId.AIR,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.MEDIUM_6_24H,
        is_optional=False,
        enabled=True,
        min_baseline_days=0.0,
        scheduler_job="faa_kicz",
        circuit_breaker_threshold=3,
        ui_badge="KICZ",
        data_source="FAA KICZ International Notices",
        label="FAA KICZ Restrictions",
        silver_dataset=None,
        module_name="air",
    ),
    # --- MARITIME ---
    ConnectorSpec(
        connector_id="ais_positions",
        domain=DomainId.MARITIME,
        role=SignalRole.PRIMARY_VOTE,
        cadence=Cadence.SLOW_DAYS,
        is_optional=False,
        enabled=True,
        min_baseline_days=7.0,
        scheduler_job="open_waters_ais",
        circuit_breaker_threshold=3,
        ui_badge="AIS",
        data_source="Open Waters AIS",
        label="Open Waters AIS Semantics & Dark Gaps",
        silver_dataset="ais_positions",
        module_name="maritime",
    ),
    ConnectorSpec(
        connector_id="digitraffic_ais",
        domain=DomainId.MARITIME,
        role=SignalRole.PRIMARY_VOTE,
        cadence=Cadence.SLOW_DAYS,
        is_optional=False,
        enabled=True,
        min_baseline_days=7.0,
        scheduler_job="digitraffic_ais",
        circuit_breaker_threshold=3,
        ui_badge="AIS-B",
        data_source="Digitraffic Baltic AIS",
        label="Digitraffic Baltic AIS",
        silver_dataset="digitraffic_ais",
        module_name="maritime",
    ),
    ConnectorSpec(
        connector_id="ofac_sdn",
        domain=DomainId.MARITIME,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.MEDIUM_6_24H,
        is_optional=False,
        enabled=True,
        min_baseline_days=0.0,
        scheduler_job="opensanctions",
        circuit_breaker_threshold=3,
        ui_badge="OFAC",
        data_source="OFAC SDN / OpenSanctions (Postgres fusion_alerts)",
        label="OFAC SDN Vessel Convergence",
        silver_dataset=None,
        module_name="maritime",
    ),
    ConnectorSpec(
        connector_id="marad_msci",
        domain=DomainId.MARITIME,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.MEDIUM_6_24H,
        is_optional=True,
        enabled=True,
        min_baseline_days=0.0,
        scheduler_job=None,
        circuit_breaker_threshold=3,
        ui_badge="MARAD",
        data_source="US MARAD MSCI Advisories",
        label="US MARAD Maritime Security Advisories",
        silver_dataset=None,
        module_name="maritime",
    ),
    # --- EW_NET ---
    ConnectorSpec(
        connector_id="gpsjam_h3",
        domain=DomainId.EW_NET,
        role=SignalRole.PRIMARY_VOTE,
        cadence=Cadence.FAST_2_12H,
        is_optional=False,
        enabled=True,
        min_baseline_days=7.0,
        scheduler_job="gpsjam",
        circuit_breaker_threshold=3,
        ui_badge="EW",
        data_source="GPSJam H3 (gated by Kp < 5.0 & n_obs >= 10)",
        label="GPSJam H3 GNSS Interference",
        silver_dataset="gpsjam_h3",
        module_name="ew_net",
    ),
    ConnectorSpec(
        connector_id="cyber_outages",
        domain=DomainId.EW_NET,
        role=SignalRole.PRIMARY_VOTE,
        cadence=Cadence.FAST_2_12H,
        is_optional=False,
        enabled=True,
        min_baseline_days=7.0,
        scheduler_job="ioda_ripestat",
        circuit_breaker_threshold=3,
        ui_badge="IODA",
        data_source="IODA / RIPEstat BGP",
        label="IODA / BGP Regional Outages",
        silver_dataset="cyber_outages",
        module_name="ew_net",
    ),
    ConnectorSpec(
        connector_id="ripestat_bgp",
        domain=DomainId.EW_NET,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.FAST_2_12H,
        is_optional=False,
        enabled=True,
        min_baseline_days=14.0,
        scheduler_job="ioda_ripestat",
        circuit_breaker_threshold=3,
        ui_badge="BGP",
        data_source="RIPEstat Country Routing Stats (2026 historical)",
        label="RIPEstat BGP Microstructure",
        silver_dataset=None,
        module_name="ew_net",
    ),
    ConnectorSpec(
        connector_id="ripe_atlas",
        domain=DomainId.EW_NET,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.FAST_2_12H,
        is_optional=True,
        enabled=True,
        min_baseline_days=7.0,
        scheduler_job=None,
        circuit_breaker_threshold=3,
        ui_badge="ATLAS",
        data_source="RIPE Atlas Public Probes",
        label="RIPE Atlas Probe Reachability",
        silver_dataset=None,
        module_name="ew_net",
    ),
    ConnectorSpec(
        connector_id="kiwisdr_band_activity",
        domain=DomainId.EW_NET,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.SLOW_DAYS,
        is_optional=True,
        enabled=False,
        min_baseline_days=7.0,
        scheduler_job=None,
        circuit_breaker_threshold=3,
        ui_badge="RF",
        data_source="KiwiSDR / WebSDR (reserved OPTIONAL_DISABLED)",
        label="KiwiSDR Band Activity",
        silver_dataset=None,
        module_name="ew_net",
    ),
    # --- GEOPHYSICAL ---
    ConnectorSpec(
        connector_id="usgs_fdsn",
        domain=DomainId.GEOPHYSICAL,
        role=SignalRole.PRIMARY_VOTE,
        cadence=Cadence.FAST_2_12H,
        is_optional=False,
        enabled=True,
        min_baseline_days=14.0,
        scheduler_job="usgs_eq",
        circuit_breaker_threshold=3,
        ui_badge="GEO",
        data_source="USGS / EMSC FDSN Event Web Service (2026 historical)",
        label="USGS Shallow Seismic / Blast Screening",
        silver_dataset=None,
        module_name="geophysical",
    ),
    # --- SAR_OPTICAL (optional) ---
    ConnectorSpec(
        connector_id="cdse_sentinel1",
        domain=DomainId.SAR_OPTICAL,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.SLOW_DAYS,
        is_optional=True,
        enabled=True,
        min_baseline_days=0.0,
        scheduler_job="cdse_sar",
        circuit_breaker_threshold=3,
        ui_badge="SAR",
        data_source="Copernicus CDSE Sentinel-1 GRD STAC",
        label="Copernicus CDSE Sentinel-1 GRD",
        silver_dataset=None,
        env_vars=("CDSE_CLIENT_ID", "CDSE_CLIENT_SECRET"),
        module_name="sar",
    ),
    # --- ORBITAL (optional corroborator) ---
    ConnectorSpec(
        connector_id="celestrak_gp",
        domain=DomainId.ORBITAL,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.SLOW_DAYS,
        is_optional=True,
        enabled=True,
        min_baseline_days=0.0,
        scheduler_job="celestrak_tle",
        circuit_breaker_threshold=3,
        ui_badge="ORB",
        data_source="CelesTrak GP JSON (Space-Track hist AUTH_MISSING)",
        label="CelesTrak Orbital Element Shifts",
        silver_dataset=None,
        module_name="orbital",
    ),
    # --- MARKETS_BEHAVIOR ---
    ConnectorSpec(
        connector_id="macro_vintages",
        domain=DomainId.MARKETS_BEHAVIOR,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.MEDIUM_6_24H,
        is_optional=False,
        enabled=True,
        min_baseline_days=7.0,
        scheduler_job="polymarket",
        circuit_breaker_threshold=3,
        ui_badge="MKT",
        data_source="Polymarket Data API v2 (prices + /v2/trades HHI)",
        label="Polymarket Odds & Microstructure",
        silver_dataset="macro_vintages",
        module_name="markets",
    ),
    # --- CONTEXT (0 physical votes) ---
    ConnectorSpec(
        connector_id="gdelt",
        domain=DomainId.CONTEXT,
        role=SignalRole.CONTEXT_ONLY,
        cadence=Cadence.CONTINUOUS_CONTEXT,
        is_optional=False,
        enabled=True,
        min_baseline_days=0.0,
        scheduler_job="gdelt_events",
        circuit_breaker_threshold=3,
        ui_badge="CTX",
        data_source="GDELT 2.0 / CAMEO (anti-echo entropy & divergence)",
        label="GDELT Rhetoric & Anti-Echo Context",
        silver_dataset=None,
        module_name="context",
    ),
    ConnectorSpec(
        connector_id="wikimedia_revisions",
        domain=DomainId.CONTEXT,
        role=SignalRole.CONTEXT_ONLY,
        cadence=Cadence.CONTINUOUS_CONTEXT,
        is_optional=False,
        enabled=True,
        min_baseline_days=14.0,
        scheduler_job=None,
        circuit_breaker_threshold=3,
        ui_badge="WIKI",
        data_source="Wikimedia Multilingual Action API (2026 historical)",
        label="Wikipedia Cross-Language Edit Velocity",
        silver_dataset=None,
        module_name="context",
    ),
    # --- ENVIRONMENTAL_GATE (0 votes) ---
    ConnectorSpec(
        connector_id="space_weather",
        domain=DomainId.ENVIRONMENTAL_GATE,
        role=SignalRole.FILTER_GATE,
        cadence=Cadence.FILTER_GATE,
        is_optional=False,
        enabled=True,
        min_baseline_days=7.0,
        scheduler_job="noaa_swpc",
        circuit_breaker_threshold=3,
        ui_badge="KP",
        data_source="NOAA SWPC Kp Index",
        label="NOAA SWPC Geomagnetic Kp Gate",
        silver_dataset="space_weather",
        module_name="gates",
    ),
    ConnectorSpec(
        connector_id="metar_sigmet_wx",
        domain=DomainId.ENVIRONMENTAL_GATE,
        role=SignalRole.FILTER_GATE,
        cadence=Cadence.FILTER_GATE,
        is_optional=False,
        enabled=True,
        min_baseline_days=0.0,
        scheduler_job="open_meteo",
        circuit_breaker_threshold=3,
        ui_badge="WX",
        data_source="NOAA AWC / IEM ASOS / Open-Meteo Marine + Lunar",
        label="Tactical Weather & Lunar Illumination Gate",
        silver_dataset=None,
        module_name="gates",
    ),
    # --- Optional / Auth-Gated Domain Hooks ---
    ConnectorSpec(
        connector_id="nasa_firms",
        domain=DomainId.ENERGY_THERMAL,
        role=SignalRole.PRIMARY_VOTE,
        cadence=Cadence.FAST_2_12H,
        is_optional=True,
        enabled=True,
        min_baseline_days=7.0,
        scheduler_job="nasa_firms",
        circuit_breaker_threshold=3,
        ui_badge="FIRMS",
        data_source="NASA FIRMS VIIRS (FIRMS_MAP_KEY via .env)",
        label="NASA FIRMS Thermal Hotspots",
        silver_dataset=None,
        env_vars=("FIRMS_MAP_KEY",),
        module_name="energy_thermal",
    ),
    ConnectorSpec(
        connector_id="institutional_travel",
        domain=DomainId.INSTITUTIONAL,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.MEDIUM_6_24H,
        is_optional=True,
        enabled=False,
        min_baseline_days=0.0,
        scheduler_job=None,
        circuit_breaker_threshold=3,
        ui_badge="GOV",
        data_source="US State RSS / UK FCDO JSON / Spain Exteriores",
        label="Coordinated Travel & Embassy Advisories",
        silver_dataset=None,
        module_name="institutional",
    ),
    ConnectorSpec(
        connector_id="land_queue_cams",
        domain=DomainId.LAND_LOGISTICS,
        role=SignalRole.CORROBORATOR,
        cadence=Cadence.MEDIUM_6_24H,
        is_optional=True,
        enabled=False,
        min_baseline_days=7.0,
        scheduler_job=None,
        circuit_breaker_threshold=3,
        ui_badge="CAM",
        data_source="Open DOT/Port Webcams (tabular ONNX, OPTIONAL_DISABLED)",
        label="Public Webcam Queue Counter",
        silver_dataset=None,
        module_name="land_logistics",
    ),
)

DOMAIN_BY_ID: dict[DomainId, DomainSpec] = {d.domain: d for d in DOMAIN_REGISTRY}
CONNECTOR_BY_ID: dict[str, ConnectorSpec] = {c.connector_id: c for c in CONNECTOR_REGISTRY}
SCHEDULER_JOB_TO_CONNECTORS: dict[str, list[str]] = {}
for _spec in CONNECTOR_REGISTRY:
    if _spec.scheduler_job:
        SCHEDULER_JOB_TO_CONNECTORS.setdefault(_spec.scheduler_job, []).append(_spec.connector_id)

_LEGACY_LABEL_TO_DOMAIN: dict[str, DomainId] = {
    "AIR": DomainId.AIR,
    "MARITIME": DomainId.MARITIME,
    "EW_NET": DomainId.EW_NET,
    "GEOPHYSICAL": DomainId.GEOPHYSICAL,
    "SAR_OPTICAL": DomainId.SAR_OPTICAL,
    "ORBITAL": DomainId.ORBITAL,
    "MARKETS_BEHAVIOR": DomainId.MARKETS_BEHAVIOR,
    "AIR_TANKER_ISR": DomainId.AIR,
    "CIVIL_AIR_AVOIDANCE": DomainId.AIR,
    "AIRSPACE_ADVISORY": DomainId.AIR,
    "MARITIME_EVASIVE": DomainId.MARITIME,
    "EW_GNSS_CLEAN": DomainId.EW_NET,
    "INFRA_OUTAGE": DomainId.EW_NET,
    "ADS-B/MIL": DomainId.AIR,
    "CZIB/NOTAM": DomainId.AIR,
    "FAA/KICZ": DomainId.AIR,
    "AIS/OFAC": DomainId.MARITIME,
    "GPSJam/EW": DomainId.EW_NET,
    "IODA/BGP": DomainId.EW_NET,
    "IODA": DomainId.EW_NET,
    "BGP": DomainId.EW_NET,
    "Sentinel-2": DomainId.SAR_OPTICAL,
    "FIRMS": DomainId.SAR_OPTICAL,
    "USGS": DomainId.GEOPHYSICAL,
    "SEISMIC": DomainId.GEOPHYSICAL,
    "PREDICTION_MARKET": DomainId.MARKETS_BEHAVIOR,
    "SOLAR_GATE": DomainId.ENVIRONMENTAL_GATE,
}

DOMAIN_TO_PHYSICAL_FAMILY: dict[str, str] = {
    k: v.value for k, v in _LEGACY_LABEL_TO_DOMAIN.items() if DOMAIN_BY_ID[v].can_trigger_high_alert
}


def map_label_to_domain(label: str) -> DomainId | None:
    """Resolve a raw sensor label, connector_id, or legacy family string to `DomainId`."""
    key = str(label or "").strip()
    if not key:
        return None
    if key in _LEGACY_LABEL_TO_DOMAIN:
        return _LEGACY_LABEL_TO_DOMAIN[key]
    if key in CONNECTOR_BY_ID:
        return CONNECTOR_BY_ID[key].domain
    low = key.lower()
    if any(t in low for t in ("tanker", "isr", "awacs", "ads-b", "adsb", "avoid", "rerout")):
        return DomainId.AIR
    if any(t in low for t in ("czib", "notam", "kicz")):
        return DomainId.AIR
    if any(t in low for t in ("ais", "ofac", "sanction", "dark_vessel", "maritime", "marad")):
        return DomainId.MARITIME
    if any(t in low for t in ("gps", "gnss", "ew_", "ioda", "bgp", "outage", "cyber", "atlas")):
        return DomainId.EW_NET
    if any(t in low for t in ("seismic", "usgs", "emsc", "blast", "geophys")):
        return DomainId.GEOPHYSICAL
    if any(t in low for t in ("sentinel", "sar", "firms")):
        return DomainId.SAR_OPTICAL
    if any(t in low for t in ("orbit", "celestrak", "tle", "spacetrack")):
        return DomainId.ORBITAL
    if "polymarket" in low or "market" in low:
        return DomainId.MARKETS_BEHAVIOR
    if "gdelt" in low or "cameo" in low or "context" in low or "wiki" in low:
        return DomainId.CONTEXT
    if any(t in low for t in ("swpc", "kp", "space_weather", "metar", "sigmet", "lunar")):
        return DomainId.ENVIRONMENTAL_GATE
    return None


def get_domain_spec(domain: DomainId | str) -> DomainSpec:
    did = domain if isinstance(domain, DomainId) else DomainId(str(domain))
    return DOMAIN_BY_ID[did]


def get_connector_spec(connector_id: str) -> ConnectorSpec:
    return CONNECTOR_BY_ID[connector_id]


def list_connectors_for_domain(domain: DomainId) -> list[ConnectorSpec]:
    return [c for c in CONNECTOR_REGISTRY if c.domain == domain]


def list_planned_domains() -> list[DomainSpec]:
    return [d for d in DOMAIN_REGISTRY if d.category == "planned" and not d.enabled]


def list_active_voting_domains(*, physical_only: bool = False) -> list[DomainSpec]:
    return [
        d
        for d in DOMAIN_REGISTRY
        if d.category == "voting"
        and d.enabled
        and (not physical_only or d.can_trigger_high_alert)
    ]


def serialize_domain_metadata() -> list[dict[str, Any]]:
    return [
        {
            "domain": d.domain.value,
            "display_name": d.display_name,
            "badge": d.badge,
            "category": d.category,
            "max_votes": d.max_votes,
            "can_trigger_high_alert": d.can_trigger_high_alert,
            "enabled": d.enabled,
            "description": d.description,
            "planned_sources": list(d.planned_sources),
            "connectors": [c.connector_id for c in list_connectors_for_domain(d.domain)],
        }
        for d in DOMAIN_REGISTRY
    ]


def validate_scheduler_jobs(job_ids: set[str]) -> dict[str, list[str]]:
    missing_jobs: list[str] = []
    unscheduled_connectors: list[str] = []
    present: list[str] = []
    for job_id, cids in sorted(SCHEDULER_JOB_TO_CONNECTORS.items()):
        enabled_cids = [cid for cid in cids if CONNECTOR_BY_ID[cid].enabled]
        if not enabled_cids:
            continue
        if job_id in job_ids:
            present.append(job_id)
        else:
            missing_jobs.append(job_id)
            unscheduled_connectors.extend(enabled_cids)
    return {
        "unscheduled_connectors": sorted(set(unscheduled_connectors)),
        "registered_jobs_present": sorted(present),
        "missing_jobs": sorted(missing_jobs),
    }
