"""Backwards-compatible re-export shim for `pipeline.signals`.

Deprecated: import directly from `pipeline.signals` or `pipeline.signals.connectors.*`.
"""

from __future__ import annotations

from pipeline.signals.connectors._common import (
    DEFAULT_SILVER_DIR,
    SIGNAL_CACHE_DIR,
)
from pipeline.signals.connectors._common import cb_is_open as _cb_is_open
from pipeline.signals.connectors._common import cb_record_fail as _cb_record_fail
from pipeline.signals.connectors._common import cb_record_ok as _cb_record_ok
from pipeline.signals.connectors.air import (
    FAA_KICZ_URL,
    compute_air_tanker_isr_and_avoidance,
    compute_airspace_closure_compound,
    fetch_faa_kicz_advisories,
)
from pipeline.signals.connectors.ew_net import compute_ew_and_infra_signals
from pipeline.signals.connectors.maritime import compute_ais_evasive_flags
from pipeline.signals.connectors.markets import (
    POLYMARKET_PRICES_URL,
    POLYMARKET_SEARCH_URL,
    MarketSignal,
    fetch_prediction_market_signal,
)
from pipeline.signals.connectors.sar import (
    CDSE_STAC_SEARCH_URL,
    query_cdse_sentinel1_scenes,
)
from pipeline.signals.health import audit_connector_health

__all__ = [
    "CDSE_STAC_SEARCH_URL",
    "DEFAULT_SILVER_DIR",
    "FAA_KICZ_URL",
    "POLYMARKET_PRICES_URL",
    "POLYMARKET_SEARCH_URL",
    "SIGNAL_CACHE_DIR",
    "MarketSignal",
    "_cb_is_open",
    "_cb_record_fail",
    "_cb_record_ok",
    "audit_connector_health",
    "compute_air_tanker_isr_and_avoidance",
    "compute_airspace_closure_compound",
    "compute_ais_evasive_flags",
    "compute_ew_and_infra_signals",
    "fetch_faa_kicz_advisories",
    "fetch_prediction_market_signal",
    "query_cdse_sentinel1_scenes",
]
