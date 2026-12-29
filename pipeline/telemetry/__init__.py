"""Sub-minute cyber, industrial thermal, geophysical & macro-physical telemetry."""

from pipeline.telemetry.bgp_microstructure import (
    MIN_MATERIAL_PFX_DROP_PCT,
    compute_atlas_rtt_loss_features,
    compute_ioda_visibility_drop,
    compute_prefix_velocity_features,
    evaluate_microstructure_gates,
    fetch_live_bgp_microstructure,
    parse_as_path_length_stats,
)
from pipeline.telemetry.geophysical_discrim import (
    TECTONIC_BOUNDARIES,
    discriminate_surface_blast,
    distance_to_plate_boundary_km,
    fetch_live_seismic_discriminated,
    nearest_plate_boundary,
)
from pipeline.telemetry.macro_physical import (
    DEFAULT_SEC_TICKERS,
    fetch_alfred_vintage,
    fetch_eia_series,
    fetch_gie_agsi_storage,
    fetch_sanctions_and_export_controls_diff,
    ingest_sec_edgar_filings,
)
from pipeline.telemetry.thermal_industrial import (
    build_persistent_flare_mask,
    fetch_and_couple_s5p_no2,
    run_live_thermal_probe,
    score_thermal_anomalies,
)

__all__ = [
    "DEFAULT_SEC_TICKERS",
    "MIN_MATERIAL_PFX_DROP_PCT",
    "TECTONIC_BOUNDARIES",
    "build_persistent_flare_mask",
    "compute_atlas_rtt_loss_features",
    "compute_ioda_visibility_drop",
    "compute_prefix_velocity_features",
    "discriminate_surface_blast",
    "distance_to_plate_boundary_km",
    "evaluate_microstructure_gates",
    "fetch_alfred_vintage",
    "fetch_and_couple_s5p_no2",
    "fetch_eia_series",
    "fetch_gie_agsi_storage",
    "fetch_live_bgp_microstructure",
    "fetch_live_seismic_discriminated",
    "fetch_sanctions_and_export_controls_diff",
    "ingest_sec_edgar_filings",
    "nearest_plate_boundary",
    "parse_as_path_length_stats",
    "run_live_thermal_probe",
    "score_thermal_anomalies",
]
