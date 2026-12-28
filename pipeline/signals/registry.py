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
            "Military tanker/ISR surges, civil corridor avoidance, "
            "and compound EASA CZIB / FAA KICZ airspace advisories."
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
            "AIS dark gaps, abnormal vessel slowdowns, Baltic regional AIS, "
            "and OFAC SDN vessel convergence."
        ),
        planned_sources=("ukmto", "imf_portwatch"),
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
            "Kp-gated GNSS interference (GPSJam H3, Kp < 5.0 & n_obs >= 10) "
            "and IODA / BGP regional connectivity outages."
        ),
        planned_sources=("cloudflare_radar", "ripe_atlas"),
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
        domain=DomainId.MARKETS_BEHAVIOR,
        display_name="Prediction Markets",
        badge="MKT",
        category="voting",
        max_votes=1,
        can_trigger_high_alert=False,
        enabled=True,
        description=(
            "Read-only Polymarket odds trend corroborating confirmation or "
            "exposing narrative decoupling (cannot trigger physical high alert alone)."
        ),
        planned_sources=("cftc_cot", "fred_alfred"),
    ),
    # --- Reserved Empty Expansion Slots (Zero Fake Data) ---
    DomainSpec(
        domain=DomainId.ENERGY_THERMAL,
        display_name="Energy & Thermal",
        badge="ENG",
        category="planned",
        max_votes=0,
        can_trigger_high_alert=False,
        enabled=False,
        description="Reserved slot for thermal anomalies and grid/gas flow shocks.",
        planned_sources=("nasa_firms", "entsog", "gie_agsi_alsi", "elexon_bmrs"),
    ),
    DomainSpec(
        domain=DomainId.LAND_LOGISTICS,
        display_name="Land & Logistics",
        badge="LND",
        category="planned",
        max_votes=0,
        can_trigger_high_alert=False,
        enabled=False,
        description="Reserved slot for border chokepoints, webcams, and rail/road disruptions.",
        planned_sources=("public_cams", "deepstate", "open_meteo"),
    ),
    DomainSpec(
        domain=DomainId.INSTITUTIONAL,
        display_name="Institutional Advisories",
        badge="INS",
        category="planned",
        max_votes=0,
        can_trigger_high_alert=False,
        enabled=False,
        description="Reserved slot for embassy travel advisories, sanctions updates, and filings.",
        planned_sources=("embassy_advisories", "opensanctions", "sec_edgar"),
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
            "GDELT / CAMEO rhetoric and stand-down counter-indicator extractor. "
            "Provides cueing and rhetoric_score only; 0 physical votes."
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
            "Solar/geomagnetic filter gates (NOAA SWPC Kp index) used to suppress "
            "false EW_NET anomalies. 0 votes; never shown as an alert domain."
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
        label="ADS-B Tanker/ISR & Civil Density",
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
        label="Open Waters AIS Dark Gaps & Slowdowns",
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
        data_source="Polymarket Data API v2 (read-only)",
        label="Polymarket Odds Trend",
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
        data_source="GDELT 2.0 / CAMEO (Postgres events)",
        label="GDELT Rhetoric & Stand-Down Context",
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
)

DOMAIN_BY_ID: dict[DomainId, DomainSpec] = {d.domain: d for d in DOMAIN_REGISTRY}
CONNECTOR_BY_ID: dict[str, ConnectorSpec] = {c.connector_id: c for c in CONNECTOR_REGISTRY}
SCHEDULER_JOB_TO_CONNECTORS: dict[str, list[str]] = {}
for _spec in CONNECTOR_REGISTRY:
    if _spec.scheduler_job:
        SCHEDULER_JOB_TO_CONNECTORS.setdefault(_spec.scheduler_job, []).append(_spec.connector_id)

# Mapping from legacy sensor/family labels to canonical DomainId
_LEGACY_LABEL_TO_DOMAIN: dict[str, DomainId] = {
    # Canonical domain IDs themselves
    "AIR": DomainId.AIR,
    "MARITIME": DomainId.MARITIME,
    "EW_NET": DomainId.EW_NET,
    "SAR_OPTICAL": DomainId.SAR_OPTICAL,
    "MARKETS_BEHAVIOR": DomainId.MARKETS_BEHAVIOR,
    # Legacy physical family strings
    "AIR_TANKER_ISR": DomainId.AIR,
    "CIVIL_AIR_AVOIDANCE": DomainId.AIR,
    "AIRSPACE_ADVISORY": DomainId.AIR,
    "MARITIME_EVASIVE": DomainId.MARITIME,
    "EW_GNSS_CLEAN": DomainId.EW_NET,
    "INFRA_OUTAGE": DomainId.EW_NET,
    # Legacy alert / event source labels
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
    "PREDICTION_MARKET": DomainId.MARKETS_BEHAVIOR,
    "SOLAR_GATE": DomainId.ENVIRONMENTAL_GATE,
}

# Backwards-compatible mapping from legacy labels to canonical physical domain IDs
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
    if any(t in low for t in ("ais", "ofac", "sanction", "dark_vessel", "maritime")):
        return DomainId.MARITIME
    if any(t in low for t in ("gps", "gnss", "ew_", "ioda", "bgp", "outage", "cyber")):
        return DomainId.EW_NET
    if any(t in low for t in ("sentinel", "sar", "firms")):
        return DomainId.SAR_OPTICAL
    if "polymarket" in low or "market" in low:
        return DomainId.MARKETS_BEHAVIOR
    if "gdelt" in low or "cameo" in low or "context" in low:
        return DomainId.CONTEXT
    if "swpc" in low or "kp" in low or "space_weather" in low:
        return DomainId.ENVIRONMENTAL_GATE
    return None


def get_domain_spec(domain: DomainId | str) -> DomainSpec:
    """Return `DomainSpec` for a `DomainId` or its string value."""
    did = domain if isinstance(domain, DomainId) else DomainId(str(domain))
    return DOMAIN_BY_ID[did]


def get_connector_spec(connector_id: str) -> ConnectorSpec:
    """Return `ConnectorSpec` by connector ID."""
    return CONNECTOR_BY_ID[connector_id]


def list_connectors_for_domain(domain: DomainId) -> list[ConnectorSpec]:
    """Return all registered connectors assigned to a given domain."""
    return [c for c in CONNECTOR_REGISTRY if c.domain == domain]


def list_planned_domains() -> list[DomainSpec]:
    """Return reserved unconfigured domains (`enabled=False`)."""
    return [d for d in DOMAIN_REGISTRY if d.category == "planned" and not d.enabled]


def list_active_voting_domains(*, physical_only: bool = False) -> list[DomainSpec]:
    """Return enabled voting domains (optionally restricted to `can_trigger_high_alert`)."""
    return [
        d
        for d in DOMAIN_REGISTRY
        if d.category == "voting"
        and d.enabled
        and (not physical_only or d.can_trigger_high_alert)
    ]


def serialize_domain_metadata() -> list[dict[str, Any]]:
    """Serialize registry domain policy metadata for API and UI consumption."""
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
    """Validate scheduled job IDs against `CONNECTOR_REGISTRY`.

    Returns:
        Dict with keys:
        - `unscheduled_connectors`: enabled connectors declaring a `scheduler_job` missing in jobs
        - `registered_jobs_present`: registry-linked scheduler jobs found in `job_ids`
        - `missing_jobs`: distinct `scheduler_job` names declared in registry but absent in jobs
    """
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
