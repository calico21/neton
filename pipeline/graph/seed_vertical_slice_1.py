"""Idempotent provenance-backed seed script for Vertical Slice #1.

Links two core global intelligence domains into the Neton v4 bitemporal ontology:
  - Semiconductors & AI CapEx (16 entities):
      TSMC, ASML, NVDA, AMD, AVGO, MU, SK_HYNIX, INTC, SMH, MNQ, ES,
      HSINCHU_SCIENCE_PARK, TAINAN_FAB18, EUV_LITHOGRAPHY, COWOS_PACKAGING, HBM_MEMORY
  - Energy, Freight & Maritime Chokepoints (17 entities):
      CHOKEPOINT_HORMUZ, CHOKEPOINT_SUEZ_BAB, CHOKEPOINT_MALACCA,
      CHOKEPOINT_TAIWAN_STRAIT, CHOKEPOINT_GIBRALTAR, CHOKEPOINT_BALTIC,
      BZ=F, CL=F, NG=F, TTF=F, XOM, CVX, SHEL, XLE, BDRY, ITA, JETS

Stores the full structured topology document in ``BronzeV4Store`` (SHA-256 + Zstd),
computes WGS-84 H3 ``res3..res7`` cell indices via ``h3.latlng_to_cell``, registers
survivorship-free ``TRADED_AS`` symbol aliases, and seeds entities, assertions, and
multi-channel typed causal edges cleanly & idempotently into PostgreSQL or memory.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime
from typing import Any

import h3
import psycopg

from pipeline.bronze import DEFAULT_BRONZE_V4_ROOT, BronzeV4Store
from pipeline.contracts_v4 import (
    BackfillMode,
    CanonicalEntity,
    CausalChannel,
    ObjectType,
    TemporalAssertion,
    TypedCausalEdge,
)
from pipeline.graph.entity_resolution import AliasRegistry
from pipeline.graph.repository import GraphRepository, PostgresGraphRepository

SEED_VALID_FROM = datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC)
SEED_INGESTED_AT = datetime(2026, 12, 29, 0, 0, 0, tzinfo=UTC)
SEED_SOURCE_ID = "neton_vertical_slice_1_topology"
SEED_URI = "urn:neton:ontology:vertical-slice-1:2026-12-29"


def _compute_h3_indices(lat: float | None, lon: float | None) -> dict[str, int | None]:
    if lat is None or lon is None:
        return {
            "h3_res3": None,
            "h3_res4": None,
            "h3_res5": None,
            "h3_res6": None,
            "h3_res7": None,
        }
    return {
        f"h3_res{res}": int(h3.str_to_int(h3.latlng_to_cell(lat, lon, res)))
        for res in (3, 4, 5, 6, 7)
    }


def _span_hash(artifact_id: str, key: str) -> str:
    return hashlib.sha256(f"{artifact_id}|{key}".encode()).hexdigest()


def _entity_specs() -> list[dict[str, Any]]:
    return [
        # --- Semiconductors & AI CapEx (16) ---
        {
            "entity_id": "TSMC",
            "object_type": "Organization",
            "canonical_name": "Taiwan Semiconductor Manufacturing Company Limited",
            "hard_ids": {"CIK": "0001046179"},
            "lat": 24.7736,
            "lon": 121.0086,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "semiconductors", "role": "leading_edge_foundry"},
            "alias": {"symbol": "TSM", "exchange": "NYSE"},
        },
        {
            "entity_id": "ASML",
            "object_type": "Organization",
            "canonical_name": "ASML Holding N.V.",
            "hard_ids": {"CIK": "0000937966"},
            "lat": 51.4044,
            "lon": 5.4216,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "semiconductors", "role": "euv_lithography_monopoly"},
            "alias": {"symbol": "ASML", "exchange": "NASDAQ"},
        },
        {
            "entity_id": "NVDA",
            "object_type": "Organization",
            "canonical_name": "NVIDIA Corporation",
            "hard_ids": {"CIK": "0001045810"},
            "lat": 37.3708,
            "lon": -121.9636,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "semiconductors", "role": "ai_accelerator_designer"},
            "alias": {"symbol": "NVDA", "exchange": "NASDAQ"},
        },
        {
            "entity_id": "AMD",
            "object_type": "Organization",
            "canonical_name": "Advanced Micro Devices, Inc.",
            "hard_ids": {"CIK": "0000002488"},
            "lat": 37.3812,
            "lon": -121.9693,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "semiconductors", "role": "cpu_gpu_designer"},
            "alias": {"symbol": "AMD", "exchange": "NASDAQ"},
        },
        {
            "entity_id": "AVGO",
            "object_type": "Organization",
            "canonical_name": "Broadcom Inc.",
            "hard_ids": {"CIK": "0001730168"},
            "lat": 37.4192,
            "lon": -122.1449,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "semiconductors", "role": "custom_asic_networking"},
            "alias": {"symbol": "AVGO", "exchange": "NASDAQ"},
        },
        {
            "entity_id": "MU",
            "object_type": "Organization",
            "canonical_name": "Micron Technology, Inc.",
            "hard_ids": {"CIK": "0000723125"},
            "lat": 43.5326,
            "lon": -116.1448,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "semiconductors", "role": "dram_hbm_memory"},
            "alias": {"symbol": "MU", "exchange": "NASDAQ"},
        },
        {
            "entity_id": "SK_HYNIX",
            "object_type": "Organization",
            "canonical_name": "SK hynix Inc.",
            "hard_ids": {},
            "lat": 37.2464,
            "lon": 127.4926,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "semiconductors", "role": "hbm_dram_leader"},
            "alias": {"symbol": "000660.KS", "exchange": "KRX"},
        },
        {
            "entity_id": "INTC",
            "object_type": "Organization",
            "canonical_name": "Intel Corporation",
            "hard_ids": {"CIK": "0000050863"},
            "lat": 37.3875,
            "lon": -121.9636,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "semiconductors", "role": "idm_foundry"},
            "alias": {"symbol": "INTC", "exchange": "NASDAQ"},
        },
        {
            "entity_id": "SMH",
            "object_type": "MarketInstrument",
            "canonical_name": "VanEck Semiconductor ETF",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "semiconductors", "instrument_type": "etf"},
            "alias": {"symbol": "SMH", "exchange": "NASDAQ"},
        },
        {
            "entity_id": "MNQ",
            "object_type": "MarketInstrument",
            "canonical_name": "Micro E-mini Nasdaq-100 Futures",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "equity_index", "instrument_type": "future"},
            "alias": {"symbol": "MNQ=F", "exchange": "CME"},
        },
        {
            "entity_id": "ES",
            "object_type": "MarketInstrument",
            "canonical_name": "E-mini S&P 500 Futures",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "equity_index", "instrument_type": "future"},
            "alias": {"symbol": "ES=F", "exchange": "CME"},
        },
        {
            "entity_id": "HSINCHU_SCIENCE_PARK",
            "object_type": "Facility",
            "canonical_name": "Hsinchu Science Park Semiconductor Cluster",
            "hard_ids": {},
            "lat": 24.7820,
            "lon": 121.0080,
            "geo_precision": "facility_exact",
            "attributes": {"domain": "semiconductors", "country": "TW"},
            "alias": None,
        },
        {
            "entity_id": "TAINAN_FAB18",
            "object_type": "Facility",
            "canonical_name": "TSMC Fab 18 (Southern Taiwan Science Park, Tainan)",
            "hard_ids": {},
            "lat": 23.1050,
            "lon": 120.2730,
            "geo_precision": "facility_exact",
            "attributes": {"domain": "semiconductors", "country": "TW", "process_nodes": "5nm/3nm"},
            "alias": None,
        },
        {
            "entity_id": "EUV_LITHOGRAPHY",
            "object_type": "Facility",
            "canonical_name": "Extreme Ultraviolet (EUV) Lithography Equipment Supply Node",
            "hard_ids": {},
            "lat": 51.4044,
            "lon": 5.4216,
            "geo_precision": "facility_cluster",
            "attributes": {"domain": "semiconductors", "bottleneck": "critical_single_source"},
            "alias": None,
        },
        {
            "entity_id": "COWOS_PACKAGING",
            "object_type": "Facility",
            "canonical_name": "CoWoS Advanced 2.5D Packaging Capacity Node",
            "hard_ids": {},
            "lat": 24.5500,
            "lon": 120.8900,
            "geo_precision": "facility_cluster",
            "attributes": {"domain": "semiconductors", "bottleneck": "advanced_packaging"},
            "alias": None,
        },
        {
            "entity_id": "HBM_MEMORY",
            "object_type": "Facility",
            "canonical_name": "High-Bandwidth Memory (HBM3E/HBM4) Supply Node",
            "hard_ids": {},
            "lat": 37.2464,
            "lon": 127.4926,
            "geo_precision": "facility_cluster",
            "attributes": {"domain": "semiconductors", "bottleneck": "ai_memory_stack"},
            "alias": None,
        },
        # --- Energy, Freight & Maritime Chokepoints (17) ---
        {
            "entity_id": "CHOKEPOINT_HORMUZ",
            "object_type": "Chokepoint",
            "canonical_name": "Strait of Hormuz",
            "hard_ids": {},
            "lat": 26.5667,
            "lon": 56.2500,
            "geo_precision": "strait_center",
            "attributes": {"domain": "maritime_chokepoint", "primary_flows": "crude,lng"},
            "alias": None,
        },
        {
            "entity_id": "CHOKEPOINT_SUEZ_BAB",
            "object_type": "Chokepoint",
            "canonical_name": "Suez Canal & Bab el-Mandeb Corridor",
            "hard_ids": {},
            "lat": 12.5833,
            "lon": 43.3333,
            "geo_precision": "strait_center",
            "attributes": {
                "domain": "maritime_chokepoint",
                "primary_flows": "container,lng,crude,subsea_cable",
            },
            "alias": None,
        },
        {
            "entity_id": "CHOKEPOINT_MALACCA",
            "object_type": "Chokepoint",
            "canonical_name": "Strait of Malacca",
            "hard_ids": {},
            "lat": 2.5000,
            "lon": 101.2000,
            "geo_precision": "strait_center",
            "attributes": {
                "domain": "maritime_chokepoint",
                "primary_flows": "crude,lng,east_asia_trade",
            },
            "alias": None,
        },
        {
            "entity_id": "CHOKEPOINT_TAIWAN_STRAIT",
            "object_type": "Chokepoint",
            "canonical_name": "Taiwan Strait",
            "hard_ids": {},
            "lat": 24.4798,
            "lon": 119.3490,
            "geo_precision": "strait_center",
            "attributes": {"domain": "maritime_chokepoint", "primary_flows": "container,semis,lng"},
            "alias": None,
        },
        {
            "entity_id": "CHOKEPOINT_GIBRALTAR",
            "object_type": "Chokepoint",
            "canonical_name": "Strait of Gibraltar",
            "hard_ids": {},
            "lat": 35.9667,
            "lon": -5.6000,
            "geo_precision": "strait_center",
            "attributes": {"domain": "maritime_chokepoint", "primary_flows": "atlantic_med_energy"},
            "alias": None,
        },
        {
            "entity_id": "CHOKEPOINT_BALTIC",
            "object_type": "Chokepoint",
            "canonical_name": "Danish Straits / Baltic Maritime Corridor",
            "hard_ids": {},
            "lat": 55.6761,
            "lon": 12.7683,
            "geo_precision": "strait_center",
            "attributes": {
                "domain": "maritime_chokepoint",
                "primary_flows": "baltic_crude,refined,subsea_infra",
            },
            "alias": None,
        },
        {
            "entity_id": "BZ=F",
            "object_type": "MarketInstrument",
            "canonical_name": "Brent Crude Oil Futures",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "energy", "instrument_type": "commodity_future"},
            "alias": {"symbol": "BZ=F", "exchange": "ICE"},
        },
        {
            "entity_id": "CL=F",
            "object_type": "MarketInstrument",
            "canonical_name": "WTI Crude Oil Futures",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "energy", "instrument_type": "commodity_future"},
            "alias": {"symbol": "CL=F", "exchange": "NYMEX"},
        },
        {
            "entity_id": "NG=F",
            "object_type": "MarketInstrument",
            "canonical_name": "Henry Hub Natural Gas Futures",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "energy", "instrument_type": "commodity_future"},
            "alias": {"symbol": "NG=F", "exchange": "NYMEX"},
        },
        {
            "entity_id": "TTF=F",
            "object_type": "MarketInstrument",
            "canonical_name": "Dutch TTF Natural Gas Futures",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "energy", "instrument_type": "commodity_future"},
            "alias": {"symbol": "TTF=F", "exchange": "ICE_ENDEX"},
        },
        {
            "entity_id": "XOM",
            "object_type": "Organization",
            "canonical_name": "Exxon Mobil Corporation",
            "hard_ids": {"CIK": "0000034088"},
            "lat": 30.0870,
            "lon": -95.4480,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "energy", "role": "integrated_oil_gas"},
            "alias": {"symbol": "XOM", "exchange": "NYSE"},
        },
        {
            "entity_id": "CVX",
            "object_type": "Organization",
            "canonical_name": "Chevron Corporation",
            "hard_ids": {"CIK": "0000093410"},
            "lat": 29.7568,
            "lon": -95.3652,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "energy", "role": "integrated_oil_gas"},
            "alias": {"symbol": "CVX", "exchange": "NYSE"},
        },
        {
            "entity_id": "SHEL",
            "object_type": "Organization",
            "canonical_name": "Shell plc",
            "hard_ids": {"CIK": "0001306965"},
            "lat": 51.5033,
            "lon": -0.1140,
            "geo_precision": "hq_campus",
            "attributes": {"domain": "energy", "role": "integrated_oil_lng"},
            "alias": {"symbol": "SHEL", "exchange": "NYSE"},
        },
        {
            "entity_id": "XLE",
            "object_type": "MarketInstrument",
            "canonical_name": "Energy Select Sector SPDR Fund",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "energy", "instrument_type": "etf"},
            "alias": {"symbol": "XLE", "exchange": "NYSE_ARCA"},
        },
        {
            "entity_id": "BDRY",
            "object_type": "MarketInstrument",
            "canonical_name": "Breakwave Dry Bulk Shipping ETF",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "freight", "instrument_type": "etf"},
            "alias": {"symbol": "BDRY", "exchange": "NYSE_ARCA"},
        },
        {
            "entity_id": "ITA",
            "object_type": "MarketInstrument",
            "canonical_name": "iShares U.S. Aerospace & Defense ETF",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "defense", "instrument_type": "etf"},
            "alias": {"symbol": "ITA", "exchange": "CBOE"},
        },
        {
            "entity_id": "JETS",
            "object_type": "MarketInstrument",
            "canonical_name": "U.S. Global Jets ETF",
            "hard_ids": {},
            "lat": None,
            "lon": None,
            "geo_precision": "non_spatial",
            "attributes": {"domain": "aviation", "instrument_type": "etf"},
            "alias": {"symbol": "JETS", "exchange": "NYSE_ARCA"},
        },
    ]


def _edge_specs() -> list[tuple[str, str, str, str, float, float, float, float]]:
    """Return ``(edge_id, src, dst, channel, weight, slack_B, sigma, half_life_h)`` tuples."""
    return [
        # --- Taiwan Strait -> Taiwan Semiconductor Manufacturing Chain ---
        (
            "vs1_e01", "CHOKEPOINT_TAIWAN_STRAIT", "HSINCHU_SCIENCE_PARK",
            "physical_proximity", 0.55, 0.10, 0.15, 168.0,
        ),
        (
            "vs1_e02", "CHOKEPOINT_TAIWAN_STRAIT", "TAINAN_FAB18",
            "physical_proximity", 0.60, 0.10, 0.15, 168.0,
        ),
        ("vs1_e03", "CHOKEPOINT_TAIWAN_STRAIT", "TSMC", "supply_volume", 0.65, 0.15, 0.10, 240.0),
        ("vs1_e04", "CHOKEPOINT_TAIWAN_STRAIT", "BDRY", "input_cost", 0.35, 0.25, 0.45, 168.0),
        (
            "vs1_e05", "CHOKEPOINT_TAIWAN_STRAIT", "ITA",
            "regulatory_access", 0.30, 0.20, 0.60, 336.0,
        ),
        ("vs1_e06", "HSINCHU_SCIENCE_PARK", "TSMC", "supply_volume", 0.50, 0.15, 0.10, 336.0),
        ("vs1_e07", "TAINAN_FAB18", "TSMC", "supply_volume", 0.55, 0.10, 0.08, 336.0),
        # --- Semiconductor Equipment, Packaging & Memory Bottlenecks ---
        ("vs1_e08", "ASML", "EUV_LITHOGRAPHY", "supply_volume", 0.85, 0.05, 0.02, 720.0),
        ("vs1_e09", "EUV_LITHOGRAPHY", "TAINAN_FAB18", "supply_volume", 0.70, 0.10, 0.05, 720.0),
        ("vs1_e10", "EUV_LITHOGRAPHY", "TSMC", "regulatory_access", 0.62, 0.15, 0.05, 720.0),
        ("vs1_e11", "EUV_LITHOGRAPHY", "INTC", "supply_volume", 0.42, 0.25, 0.15, 720.0),
        ("vs1_e12", "SK_HYNIX", "HBM_MEMORY", "supply_volume", 0.72, 0.10, 0.15, 504.0),
        ("vs1_e13", "MU", "HBM_MEMORY", "supply_volume", 0.45, 0.20, 0.25, 504.0),
        ("vs1_e14", "HBM_MEMORY", "COWOS_PACKAGING", "supply_volume", 0.60, 0.15, 0.15, 336.0),
        ("vs1_e15", "TSMC", "COWOS_PACKAGING", "supply_volume", 0.78, 0.05, 0.08, 336.0),
        ("vs1_e16", "COWOS_PACKAGING", "NVDA", "supply_volume", 0.72, 0.10, 0.10, 240.0),
        ("vs1_e17", "COWOS_PACKAGING", "AMD", "supply_volume", 0.48, 0.20, 0.25, 240.0),
        ("vs1_e18", "COWOS_PACKAGING", "AVGO", "supply_volume", 0.45, 0.20, 0.25, 240.0),
        ("vs1_e19", "TSMC", "NVDA", "supply_volume", 0.60, 0.12, 0.12, 240.0),
        ("vs1_e20", "TSMC", "AMD", "supply_volume", 0.50, 0.18, 0.22, 240.0),
        ("vs1_e21", "TSMC", "AVGO", "supply_volume", 0.44, 0.20, 0.25, 240.0),
        ("vs1_e22", "HBM_MEMORY", "NVDA", "input_cost", 0.42, 0.15, 0.20, 336.0),
        ("vs1_e23", "NVDA", "TSMC", "revenue_demand", 0.22, 0.30, 0.35, 336.0),
        ("vs1_e24", "NVDA", "SMH", "liquidity_funding", 0.48, 0.05, 0.30, 120.0),
        ("vs1_e25", "TSMC", "SMH", "liquidity_funding", 0.42, 0.05, 0.30, 120.0),
        ("vs1_e26", "ASML", "SMH", "liquidity_funding", 0.28, 0.05, 0.35, 120.0),
        ("vs1_e27", "AVGO", "SMH", "liquidity_funding", 0.30, 0.05, 0.35, 120.0),
        ("vs1_e28", "AMD", "SMH", "liquidity_funding", 0.24, 0.05, 0.40, 120.0),
        ("vs1_e29", "MU", "SMH", "liquidity_funding", 0.20, 0.05, 0.45, 120.0),
        ("vs1_e30", "INTC", "SMH", "liquidity_funding", 0.14, 0.10, 0.55, 120.0),
        ("vs1_e31", "SMH", "MNQ", "liquidity_funding", 0.55, 0.10, 0.35, 72.0),
        ("vs1_e32", "MNQ", "ES", "liquidity_funding", 0.48, 0.15, 0.40, 72.0),
        # --- Strait of Hormuz -> Energy, LNG, Tankers & Downstream ---
        ("vs1_e33", "CHOKEPOINT_HORMUZ", "BZ=F", "supply_volume", 0.78, 0.15, 0.12, 168.0),
        ("vs1_e34", "CHOKEPOINT_HORMUZ", "CL=F", "supply_volume", 0.62, 0.25, 0.20, 168.0),
        ("vs1_e35", "CHOKEPOINT_HORMUZ", "TTF=F", "supply_volume", 0.58, 0.20, 0.18, 168.0),
        ("vs1_e36", "CHOKEPOINT_HORMUZ", "NG=F", "supply_volume", 0.28, 0.35, 0.45, 168.0),
        ("vs1_e37", "CHOKEPOINT_HORMUZ", "BDRY", "input_cost", 0.40, 0.20, 0.40, 168.0),
        ("vs1_e38", "CHOKEPOINT_HORMUZ", "ITA", "regulatory_access", 0.26, 0.20, 0.60, 240.0),
        (
            "vs1_e39", "CHOKEPOINT_HORMUZ", "CHOKEPOINT_MALACCA",
            "physical_proximity", 0.32, 0.25, 0.45, 168.0,
        ),
        # --- Suez / Bab el-Mandeb, Malacca, Gibraltar & Baltic ---
        ("vs1_e40", "CHOKEPOINT_SUEZ_BAB", "BZ=F", "supply_volume", 0.42, 0.25, 0.35, 168.0),
        ("vs1_e41", "CHOKEPOINT_SUEZ_BAB", "TTF=F", "supply_volume", 0.48, 0.25, 0.30, 168.0),
        ("vs1_e42", "CHOKEPOINT_SUEZ_BAB", "BDRY", "input_cost", 0.58, 0.15, 0.28, 168.0),
        (
            "vs1_e43", "CHOKEPOINT_SUEZ_BAB", "CHOKEPOINT_GIBRALTAR",
            "physical_proximity", 0.36, 0.30, 0.40, 168.0,
        ),
        ("vs1_e44", "CHOKEPOINT_MALACCA", "BZ=F", "supply_volume", 0.46, 0.25, 0.30, 168.0),
        (
            "vs1_e45", "CHOKEPOINT_MALACCA", "CHOKEPOINT_TAIWAN_STRAIT",
            "physical_proximity", 0.28, 0.30, 0.40, 168.0,
        ),
        ("vs1_e46", "CHOKEPOINT_MALACCA", "TSMC", "input_cost", 0.24, 0.30, 0.45, 240.0),
        ("vs1_e47", "CHOKEPOINT_GIBRALTAR", "TTF=F", "supply_volume", 0.30, 0.30, 0.45, 168.0),
        ("vs1_e48", "CHOKEPOINT_BALTIC", "BZ=F", "supply_volume", 0.28, 0.30, 0.45, 168.0),
        ("vs1_e49", "CHOKEPOINT_BALTIC", "TTF=F", "supply_volume", 0.38, 0.25, 0.35, 168.0),
        # --- Energy Futures -> Majors, Sector ETFs, Aviation & Cross-Domain ---
        ("vs1_e50", "BZ=F", "CL=F", "input_cost", 0.55, 0.10, 0.25, 72.0),
        ("vs1_e51", "BZ=F", "XOM", "revenue_demand", 0.50, 0.20, 0.35, 168.0),
        ("vs1_e52", "BZ=F", "CVX", "revenue_demand", 0.48, 0.20, 0.35, 168.0),
        ("vs1_e53", "BZ=F", "SHEL", "revenue_demand", 0.52, 0.20, 0.30, 168.0),
        ("vs1_e54", "TTF=F", "SHEL", "revenue_demand", 0.38, 0.20, 0.30, 168.0),
        ("vs1_e55", "CL=F", "XOM", "revenue_demand", 0.36, 0.20, 0.35, 168.0),
        ("vs1_e56", "CL=F", "CVX", "revenue_demand", 0.34, 0.20, 0.35, 168.0),
        ("vs1_e57", "NG=F", "XLE", "revenue_demand", 0.22, 0.25, 0.45, 168.0),
        ("vs1_e58", "XOM", "XLE", "liquidity_funding", 0.46, 0.05, 0.30, 120.0),
        ("vs1_e59", "CVX", "XLE", "liquidity_funding", 0.36, 0.05, 0.35, 120.0),
        ("vs1_e60", "BZ=F", "JETS", "input_cost", -0.45, 0.15, 0.30, 120.0),
        ("vs1_e61", "CL=F", "JETS", "input_cost", -0.30, 0.15, 0.35, 120.0),
        ("vs1_e62", "BZ=F", "ES", "input_cost", -0.18, 0.35, 0.50, 168.0),
        ("vs1_e63", "TTF=F", "ASML", "input_cost", 0.22, 0.30, 0.45, 240.0),
        ("vs1_e64", "XLE", "ES", "liquidity_funding", 0.14, 0.20, 0.55, 120.0),
        # --- Epistemic / Contradicts example (CONTRADICTS excluded from shock flow) ---
        (
            "vs1_e65", "CHOKEPOINT_TAIWAN_STRAIT", "CHOKEPOINT_HORMUZ",
            "epistemic", 0.10, 0.50, 0.80, 336.0,
        ),
        ("vs1_e66", "INTC", "TSMC", "CONTRADICTS", 0.35, 0.40, 0.50, 720.0),
    ]


def build_topology_document() -> dict[str, Any]:
    """Assemble deterministic JSON provenance document for Vertical Slice #1."""
    return {
        "schema": "neton.v4.ontology.vertical_slice_1",
        "version": "1.0.0",
        "created_at_utc": SEED_INGESTED_AT.isoformat(),
        "valid_from_utc": SEED_VALID_FROM.isoformat(),
        "description": (
            "Provenance-backed Vertical Slice #1 ontology linking Semiconductors/AI CapEx "
            "and Energy/Freight/Maritime Chokepoints for Neton v4 OMNISCIENCE."
        ),
        "entities": _entity_specs(),
        "edges": [
            {
                "edge_id": e[0],
                "src": e[1],
                "dst": e[2],
                "channel": e[3],
                "weight": e[4],
                "slack_buffer_B": e[5],
                "substitutability_sigma": e[6],
                "half_life_hours": e[7],
            }
            for e in _edge_specs()
        ],
    }


def seed_into_repo(
    repo: GraphRepository,
    bronze_store: BronzeV4Store | None = None,
) -> dict[str, Any]:
    """Store topology provenance in Bronze and idempotently seed ``repo``.

    Returns counts and the real SHA-256 ``artifact_id``.
    """
    store = bronze_store or BronzeV4Store(root=DEFAULT_BRONZE_V4_ROOT)
    doc = build_topology_document()
    raw_bytes = json.dumps(doc, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")

    ref, deduplicated = store.put_bytes(
        raw_bytes,
        source_id=SEED_SOURCE_ID,
        uri=SEED_URI,
        content_type="application/json",
        fetched_at_utc=SEED_INGESTED_AT,
        backfill_mode=BackfillMode.RETROSPECTIVE_WARMUP,
    )

    if isinstance(repo, PostgresGraphRepository):
        with psycopg.connect(repo.dsn) as conn:
            store.index_in_db(conn, ref)
            conn.commit()

    alias_registry = AliasRegistry()
    entity_count = 0
    assertion_count = 0
    edge_count = 0

    for spec in _entity_specs():
        lat = spec["lat"]
        lon = spec["lon"]
        h3_idx = _compute_h3_indices(lat, lon)
        eid = str(spec["entity_id"])
        ent = CanonicalEntity(
            entity_id=eid,
            object_type=ObjectType(str(spec["object_type"])),
            canonical_name=str(spec["canonical_name"]),
            hard_ids=dict(spec["hard_ids"]),
            lat=float(lat) if lat is not None else None,
            lon=float(lon) if lon is not None else None,
            h3_res3=h3_idx["h3_res3"],
            h3_res4=h3_idx["h3_res4"],
            h3_res5=h3_idx["h3_res5"],
            h3_res6=h3_idx["h3_res6"],
            h3_res7=h3_idx["h3_res7"],
            geo_precision=str(spec["geo_precision"]),
            valid_from=SEED_VALID_FROM,
            valid_to=None,
            ingested_at=SEED_INGESTED_AT,
            retracted_at=None,
            provenance_artifact_id=ref.artifact_id,
            provenance_span_hash=_span_hash(ref.artifact_id, f"entity:{eid}"),
            attributes=dict(spec["attributes"]),
        )
        repo.upsert_entity(ent)
        entity_count += 1

        alias = spec.get("alias")
        if alias is not None:
            alias_registry.register_alias(
                entity_id=eid,
                symbol=str(alias["symbol"]),
                exchange=str(alias["exchange"]),
                valid_from=SEED_VALID_FROM,
                valid_to=None,
                ingested_at=SEED_INGESTED_AT,
                artifact_id=ref.artifact_id,
            )

        # Anchor an exact substring-verified provenance assertion for each entity.
        quote_substr = f'"entity_id": "{eid}"'
        verified, span_meta = store.verify_quote_span(ref.artifact_id, quote_substr)
        span_h = (
            str(span_meta["span_hash"])
            if verified
            else _span_hash(ref.artifact_id, f"assertion:{eid}")
        )
        asrt = TemporalAssertion(
            assertion_id=f"vs1_asrt_{eid.lower()}",
            subject_entity_id=eid,
            predicate="CLASSIFIED_DOMAIN",
            object_value=str(spec["attributes"].get("domain", "core")),
            confidence=1.0,
            valid_from=SEED_VALID_FROM,
            valid_to=None,
            ingested_at=SEED_INGESTED_AT,
            retracted_at=None,
            artifact_id=ref.artifact_id,
            provenance_span_hash=span_h,
            verbatim_quote=quote_substr if verified else "",
            h3_res3=h3_idx["h3_res3"],
            h3_res4=h3_idx["h3_res4"],
            h3_res5=h3_idx["h3_res5"],
            h3_res6=h3_idx["h3_res6"],
            h3_res7=h3_idx["h3_res7"],
            backfill_mode=BackfillMode.RETROSPECTIVE_WARMUP,
        )
        repo.upsert_assertion(asrt)
        assertion_count += 1

    aliases_inserted = 0
    if isinstance(repo, PostgresGraphRepository):
        aliases_inserted = alias_registry.save_to_postgres(repo.dsn)

    for (
        edge_id,
        src,
        dst,
        channel_str,
        weight,
        slack_b,
        sigma,
        half_life_h,
    ) in _edge_specs():
        edge = TypedCausalEdge(
            edge_id=edge_id,
            src_entity_id=src,
            dst_entity_id=dst,
            channel=CausalChannel(channel_str),
            weight=weight,
            slack_buffer_B=slack_b,
            substitutability_sigma=sigma,
            half_life_hours=half_life_h,
            branch_id=None,
            valid_from=SEED_VALID_FROM,
            valid_to=None,
            ingested_at=SEED_INGESTED_AT,
            retracted_at=None,
            artifact_id=ref.artifact_id,
            provenance_span_hash=_span_hash(ref.artifact_id, f"edge:{edge_id}"),
        )
        repo.upsert_edge(edge)
        edge_count += 1

    return {
        "artifact_id": ref.artifact_id,
        "bronze_deduplicated": deduplicated,
        "entities_seeded": entity_count,
        "assertions_seeded": assertion_count,
        "edges_seeded": edge_count,
        "aliases_total": len(alias_registry.records),
        "aliases_inserted": aliases_inserted,
    }


def main() -> None:
    dsn = os.environ.get(
        "NETON_DATABASE_URL",
        os.environ.get(
            "DATABASE_URL",
            "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo",
        ),
    )
    repo = PostgresGraphRepository(dsn=dsn)
    store = BronzeV4Store(root=DEFAULT_BRONZE_V4_ROOT)
    summary = seed_into_repo(repo, bronze_store=store)
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
