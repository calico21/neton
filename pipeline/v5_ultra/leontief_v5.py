"""Expanded, provenance-backed structural Leontief shock graph for Neton v5 ULTRA.

Strictly frozen from public-domain supply-chain, maritime, semiconductor, energy,
and macro-financial economics **BEFORE** touching any historical return data.
Zero market-return imports, zero database reads, zero fitted parameters.

Graph representation:
    - ``rustworkx.PyDiGraph`` for typed topology and path provenance
    - ``scipy.sparse.csr_matrix`` for damped Leontief propagation

Propagation math:
    Effective directed edge weight (``src -> dst``):
        ``W_eff[dst, src] = signed_weight * (1 + 0.5 * (1 - sigma)) / (1 + B_dst)``
    where ``sigma`` is ``substitutability_sigma`` in ``[0, 1]`` and ``B_dst`` is
    ``slack_buffer_B`` (>= 0) at destination node ``dst``.

    Spectral stability clamp (always enforced, including cyclic graphs):
        ``rho = max(|eigvals(W_eff)|)``
        If ``gamma * rho > 0.90``, scale ``gamma = 0.90 / rho`` so
        ``rho(gamma * W_eff) <= 0.90``.

    Exact Leontief solve (cross-checked against convergent Neumann series < 1e-6):
        ``delta_x = (I - gamma * W_eff)^(-1) s_0``

Sign convention (strictly consistent across all nodes):
    - Structural disruption/tightening nodes (``maritime_chokepoint``,
      ``strategic_port``, ``supply_bottleneck``, ``regulatory_regime``):
      ``+1.0`` represents disruption, closure, outage, shortage, or restriction.
    - Financial/market nodes (``corporate``, ``etf``):
      ``+`` represents positive price/earnings/freight-rate impact;
      ``-`` represents negative cost/output/valuation impact.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import h3
import numpy as np
import rustworkx as rx
import scipy.sparse as sp
import scipy.sparse.linalg as spla

logger = logging.getLogger(__name__)

CausalChannel = Literal[
    "supply_volume",
    "input_cost",
    "revenue_demand",
    "regulatory_access",
    "liquidity_funding",
    "risk_off_hedge",
]

NodeType = Literal[
    "maritime_chokepoint",
    "strategic_port",
    "supply_bottleneck",
    "regulatory_regime",
    "corporate",
    "etf",
]

ALL_CHANNELS: tuple[CausalChannel, ...] = (
    "supply_volume",
    "input_cost",
    "revenue_demand",
    "regulatory_access",
    "liquidity_funding",
    "risk_off_hedge",
)

ETF_SYMBOLS: tuple[str, ...] = (
    "USO",
    "BNO",
    "UNG",
    "UGA",
    "XLE",
    "XOP",
    "OIH",
    "ITA",
    "JETS",
    "BDRY",
    "BOAT",
    "SMH",
    "SOXX",
    "GLD",
    "SLV",
    "TLT",
    "IEF",
    "UUP",
    "SPY",
    "QQQ",
)

REQUIRED_CHOKEPOINTS_AND_PORTS: tuple[str, ...] = (
    "CHOKE_HORMUZ",
    "CHOKE_SUEZ",
    "CHOKE_BAB_EL_MANDEB",
    "CHOKE_MALACCA",
    "CHOKE_PANAMA",
    "CHOKE_BOSPORUS",
    "CHOKE_GIBRALTAR",
    "CHOKE_TAIWAN_STRAIT",
    "CHOKE_DANISH_STRAITS",
    "PORT_ROTTERDAM",
    "PORT_SINGAPORE",
    "PORT_KAOHSIUNG",
)

REQUIRED_BOTTLENECKS: tuple[str, ...] = (
    "BN_EUV_LITHO",
    "BN_COWOS_PKG",
    "BN_HBM_MEM",
    "BN_LNG_LIQ",
    "BN_VLCC_TANKER",
    "BN_DRY_BULK",
    "BN_SUBSEA_CABLE",
    "BN_REFINERY_CRACK",
)

REQUIRED_CORPORATES: tuple[str, ...] = (
    "CORP_TSM",
    "CORP_ASML",
    "CORP_NVDA",
    "CORP_AMD",
    "CORP_AVGO",
    "CORP_MU",
    "CORP_INTC",
    "CORP_XOM",
    "CORP_CVX",
    "CORP_SHEL",
    "CORP_MAERSK",
    "CORP_LMT",
    "CORP_RTX",
    "CORP_DAL",
    "CORP_UAL",
)

DEFAULT_GAMMA: float = 0.72
MAX_SPECTRAL_RADIUS: float = 0.90
BOTTLENECK_KAPPA: float = 0.50
NEUMANN_MAX_ITER: int = 400
NEUMANN_TOL: float = 1e-10
EXACT_VS_NEUMANN_TOL: float = 1e-6

FROZEN_SNAPSHOT_PATH = Path("data/v5_ultra/leontief_v5_frozen.json")
SCHEMA_VERSION = "leontief-v5-ultra-1.0.0"

CANONICAL_SCENARIOS: dict[str, tuple[str, float, str]] = {
    "hormuz_shock": (
        "CHOKE_HORMUZ",
        1.0,
        "Strait of Hormuz closure disrupting Gulf crude, LNG, and tanker transits.",
    ),
    "red_sea_shock": (
        "CHOKE_BAB_EL_MANDEB",
        1.0,
        "Bab el-Mandeb disruption forcing Cape of Good Hope maritime rerouting.",
    ),
    "taiwan_shock": (
        "CHOKE_TAIWAN_STRAIT",
        1.0,
        "Taiwan Strait blockade halting Kaohsiung flows and leading-edge fabs.",
    ),
    "panama_shock": (
        "CHOKE_PANAMA",
        1.0,
        "Panama Canal drought/transit curtailment shifting global LNG/bulk/liner routes.",
    ),
    "bis_euv_shock": (
        "REG_US_BIS",
        1.0,
        "U.S. BIS export-control tightening on EUV lithography and advanced AI silicon.",
    ),
    "black_sea_shock": (
        "CHOKE_BOSPORUS",
        1.0,
        "Bosporus/Black Sea disruption constraining oil, grain, and fertilizer exports.",
    ),
}


def _h3_res4_int(lat: float, lon: float) -> int:
    """Compute signed 64-bit H3 resolution-4 BIGINT cell index."""
    return int(h3.str_to_int(h3.latlng_to_cell(lat, lon, 4)))


@dataclass(frozen=True)
class EntityNode:
    """Provenance-backed structural graph entity."""

    entity_id: str
    node_type: NodeType
    name: str
    lat: float
    lon: float
    h3_res4: int
    ticker_or_id: str
    slack_buffer_B: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize entity deterministically for hashing and JSON persistence."""
        return {
            "entity_id": self.entity_id,
            "node_type": self.node_type,
            "name": self.name,
            "lat": round(self.lat, 4),
            "lon": round(self.lon, 4),
            "h3_res4": self.h3_res4,
            "ticker_or_id": self.ticker_or_id,
            "slack_buffer_B": round(self.slack_buffer_B, 4),
        }


@dataclass(frozen=True)
class CausalEdge:
    """Typed, signed structural causal edge between two entities."""

    src: str
    dst: str
    channel: CausalChannel
    weight: float
    substitutability_sigma: float
    slack_buffer_B: float
    rationale: str

    @property
    def effective_weight(self) -> float:
        """Compute ``weight * (1 + 0.5 * (1 - sigma)) / (1 + B_dst)``."""
        amplification = 1.0 + BOTTLENECK_KAPPA * (1.0 - self.substitutability_sigma)
        return float(self.weight * amplification / (1.0 + self.slack_buffer_B))

    def to_dict(self) -> dict[str, Any]:
        """Serialize edge deterministically for hashing and JSON persistence."""
        return {
            "src": self.src,
            "dst": self.dst,
            "channel": self.channel,
            "weight": round(self.weight, 6),
            "substitutability_sigma": round(self.substitutability_sigma, 4),
            "slack_buffer_B": round(self.slack_buffer_B, 4),
            "effective_weight": round(self.effective_weight, 8),
            "rationale": self.rationale,
        }


def _make_node(
    entity_id: str,
    node_type: NodeType,
    name: str,
    lat: float,
    lon: float,
    ticker_or_id: str,
    slack_buffer_B: float,
) -> EntityNode:
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        raise ValueError(f"Invalid coordinates for {entity_id}: ({lat}, {lon})")
    if slack_buffer_B < 0.0:
        raise ValueError(f"slack_buffer_B must be >= 0 for {entity_id}, got {slack_buffer_B}")
    return EntityNode(
        entity_id=entity_id,
        node_type=node_type,
        name=name,
        lat=lat,
        lon=lon,
        h3_res4=_h3_res4_int(lat, lon),
        ticker_or_id=ticker_or_id,
        slack_buffer_B=slack_buffer_B,
    )


def _build_nodes() -> tuple[EntityNode, ...]:
    """Build the 60 frozen public-domain entities (12 chokepoints/ports, 10 bottlenecks,
    3 regulatory regimes, 15 core corporates, 20 liquid ETFs).
    """
    raw: list[EntityNode] = [
        # --- 12 Maritime Chokepoints & Strategic Ports ---
        _make_node(
            "CHOKE_HORMUZ",
            "maritime_chokepoint",
            "Strait of Hormuz",
            26.5667,
            56.2500,
            "IMF:choke_hormuz",
            0.10,
        ),
        _make_node(
            "CHOKE_SUEZ",
            "maritime_chokepoint",
            "Suez Canal",
            30.4550,
            32.3490,
            "IMF:choke_suez",
            0.25,
        ),
        _make_node(
            "CHOKE_BAB_EL_MANDEB",
            "maritime_chokepoint",
            "Bab el-Mandeb Strait",
            12.5833,
            43.3333,
            "IMF:choke_bab_el_mandeb",
            0.20,
        ),
        _make_node(
            "CHOKE_MALACCA",
            "maritime_chokepoint",
            "Strait of Malacca",
            2.5000,
            101.2000,
            "IMF:choke_malacca",
            0.18,
        ),
        _make_node(
            "CHOKE_PANAMA",
            "maritime_chokepoint",
            "Panama Canal",
            9.0800,
            -79.6800,
            "IMF:choke_panama",
            0.22,
        ),
        _make_node(
            "CHOKE_BOSPORUS",
            "maritime_chokepoint",
            "Bosporus & Turkish Straits",
            41.1200,
            29.0700,
            "IMF:choke_bosporus",
            0.15,
        ),
        _make_node(
            "CHOKE_GIBRALTAR",
            "maritime_chokepoint",
            "Strait of Gibraltar",
            35.9800,
            -5.5800,
            "IMF:choke_gibraltar",
            0.35,
        ),
        _make_node(
            "CHOKE_TAIWAN_STRAIT",
            "maritime_chokepoint",
            "Taiwan Strait",
            24.5000,
            119.5000,
            "IMF:choke_taiwan_strait",
            0.08,
        ),
        _make_node(
            "CHOKE_DANISH_STRAITS",
            "maritime_chokepoint",
            "Danish Straits",
            55.5000,
            10.9500,
            "IMF:choke_danish_straits",
            0.28,
        ),
        _make_node(
            "PORT_ROTTERDAM",
            "strategic_port",
            "Port of Rotterdam",
            51.9244,
            4.4777,
            "UNLOCODE:NLRTM",
            0.30,
        ),
        _make_node(
            "PORT_SINGAPORE",
            "strategic_port",
            "Port of Singapore",
            1.2644,
            103.8220,
            "UNLOCODE:SGSIN",
            0.28,
        ),
        _make_node(
            "PORT_KAOHSIUNG",
            "strategic_port",
            "Port of Kaohsiung",
            22.6163,
            120.2830,
            "UNLOCODE:TWKHH",
            0.15,
        ),
        # --- 10 Physical Supply Bottlenecks (8 required + 2 maritime/ag bottlenecks) ---
        _make_node(
            "BN_EUV_LITHO",
            "supply_bottleneck",
            "EUV Lithography Equipment",
            51.4216,
            5.4050,
            "HS:848620_EUV",
            0.05,
        ),
        _make_node(
            "BN_COWOS_PKG",
            "supply_bottleneck",
            "CoWoS Advanced Packaging",
            24.7736,
            121.0080,
            "SEMI:COWOS_PKG",
            0.08,
        ),
        _make_node(
            "BN_HBM_MEM",
            "supply_bottleneck",
            "HBM High-Bandwidth Memory",
            37.2431,
            127.0770,
            "SEMI:HBM_DRAM",
            0.10,
        ),
        _make_node(
            "BN_LNG_LIQ",
            "supply_bottleneck",
            "LNG Liquefaction & Export Trains",
            25.9200,
            51.5300,
            "EIA:LNG_LIQ",
            0.14,
        ),
        _make_node(
            "BN_VLCC_TANKER",
            "supply_bottleneck",
            "VLCC Crude Tanker Fleet",
            29.3759,
            47.9774,
            "IMO:VLCC_FLEET",
            0.16,
        ),
        _make_node(
            "BN_DRY_BULK",
            "supply_bottleneck",
            "Global Dry Bulk Fleet",
            31.2304,
            121.4737,
            "IMO:DRY_BULK",
            0.25,
        ),
        _make_node(
            "BN_SUBSEA_CABLE",
            "supply_bottleneck",
            "Subsea Fiber-Optic Cables",
            11.8251,
            42.5903,
            "TELEGEO:SUBSEA_CABLE",
            0.18,
        ),
        _make_node(
            "BN_REFINERY_CRACK",
            "supply_bottleneck",
            "Complex Refining & Crack Spreads",
            29.7355,
            -95.2720,
            "EIA:REFINERY_UTIL",
            0.16,
        ),
        _make_node(
            "BN_CONTAINER_FLEET",
            "supply_bottleneck",
            "Global Container Liner Fleet",
            22.3193,
            114.1694,
            "UNCTAD:TEU_FLEET",
            0.22,
        ),
        _make_node(
            "BN_GRAIN_EXPORT",
            "supply_bottleneck",
            "Black Sea Grain & Fertilizer Corridor",
            46.4825,
            30.7233,
            "FAO:GRAIN_BLACKSEA",
            0.20,
        ),
        # --- 3 Structural Regulatory / Supply Policy Regimes ---
        _make_node(
            "REG_US_BIS",
            "regulatory_regime",
            "U.S. BIS Semiconductor Export Controls",
            38.8936,
            -77.0329,
            "DOC:BIS_EAR",
            0.12,
        ),
        _make_node(
            "REG_SANCTIONS_ENERGY",
            "regulatory_regime",
            "G7/EU Energy Sanctions & Price Cap",
            50.8466,
            4.3528,
            "G7:ENERGY_SANCTIONS",
            0.20,
        ),
        _make_node(
            "REG_OPEC_SPARECAP",
            "regulatory_regime",
            "OPEC+ Spare Production Buffer",
            48.2082,
            16.3738,
            "OPEC:SPARE_CAP",
            0.28,
        ),
        # --- 15 Core Corporates ---
        _make_node(
            "CORP_TSM",
            "corporate",
            "Taiwan Semiconductor Manufacturing",
            24.7736,
            121.0080,
            "TSM",
            0.12,
        ),
        _make_node(
            "CORP_ASML",
            "corporate",
            "ASML Holding NV",
            51.4216,
            5.4050,
            "ASML",
            0.15,
        ),
        _make_node(
            "CORP_NVDA",
            "corporate",
            "NVIDIA Corporation",
            37.3708,
            -121.9647,
            "NVDA",
            0.18,
        ),
        _make_node(
            "CORP_AMD",
            "corporate",
            "Advanced Micro Devices",
            37.3827,
            -121.9690,
            "AMD",
            0.22,
        ),
        _make_node(
            "CORP_AVGO",
            "corporate",
            "Broadcom Inc",
            37.3944,
            -122.1489,
            "AVGO",
            0.22,
        ),
        _make_node(
            "CORP_MU",
            "corporate",
            "Micron Technology",
            43.5292,
            -116.1436,
            "MU",
            0.20,
        ),
        _make_node(
            "CORP_INTC",
            "corporate",
            "Intel Corporation",
            37.3875,
            -121.9636,
            "INTC",
            0.28,
        ),
        _make_node(
            "CORP_XOM",
            "corporate",
            "Exxon Mobil Corporation",
            30.0972,
            -95.4480,
            "XOM",
            0.30,
        ),
        _make_node(
            "CORP_CVX",
            "corporate",
            "Chevron Corporation",
            29.7568,
            -95.3677,
            "CVX",
            0.32,
        ),
        _make_node(
            "CORP_SHEL",
            "corporate",
            "Shell plc",
            51.5033,
            -0.1140,
            "SHEL",
            0.32,
        ),
        _make_node(
            "CORP_MAERSK",
            "corporate",
            "A.P. Moller - Maersk",
            55.6870,
            12.5980,
            "MAERSK-B.CO",
            0.24,
        ),
        _make_node(
            "CORP_LMT",
            "corporate",
            "Lockheed Martin Corporation",
            39.0298,
            -77.1471,
            "LMT",
            0.30,
        ),
        _make_node(
            "CORP_RTX",
            "corporate",
            "RTX Corporation",
            38.8951,
            -77.0715,
            "RTX",
            0.30,
        ),
        _make_node(
            "CORP_DAL",
            "corporate",
            "Delta Air Lines",
            33.6579,
            -84.4220,
            "DAL",
            0.26,
        ),
        _make_node(
            "CORP_UAL",
            "corporate",
            "United Airlines Holdings",
            41.8789,
            -87.6360,
            "UAL",
            0.26,
        ),
        # --- 20 Liquid ETFs (exact Yahoo 20-ETF universe) ---
        _make_node("USO", "etf", "United States Oil Fund", 35.9848, -96.7669, "USO", 0.22),
        _make_node("BNO", "etf", "United States Brent Oil Fund", 51.5155, -0.0922, "BNO", 0.22),
        _make_node("UNG", "etf", "United States Natural Gas Fund", 29.9144, -92.1047, "UNG", 0.24),
        _make_node("UGA", "etf", "United States Gasoline Fund", 40.7069, -74.0113, "UGA", 0.24),
        _make_node("XLE", "etf", "Energy Select Sector SPDR", 29.7604, -95.3698, "XLE", 0.35),
        _make_node("XOP", "etf", "SPDR S&P Oil & Gas E&P", 31.9973, -102.0779, "XOP", 0.28),
        _make_node("OIH", "etf", "VanEck Oil Services ETF", 29.7604, -95.3698, "OIH", 0.26),
        _make_node(
            "ITA", "etf", "iShares U.S. Aerospace & Defense", 38.8719, -77.0563, "ITA", 0.35
        ),
        _make_node("JETS", "etf", "U.S. Global Jets ETF", 29.4241, -98.4936, "JETS", 0.28),
        _make_node(
            "BDRY", "etf", "Breakwave Dry Bulk Shipping ETF", 40.7069, -74.0113, "BDRY", 0.18
        ),
        _make_node(
            "BOAT", "etf", "SonicShares Global Shipping ETF", 40.7069, -74.0113, "BOAT", 0.22
        ),
        _make_node("SMH", "etf", "VanEck Semiconductor ETF", 37.3861, -122.0839, "SMH", 0.26),
        _make_node("SOXX", "etf", "iShares Semiconductor ETF", 37.3861, -122.0839, "SOXX", 0.28),
        _make_node("GLD", "etf", "SPDR Gold Shares", 51.5155, -0.0922, "GLD", 0.45),
        _make_node("SLV", "etf", "iShares Silver Trust", 51.5155, -0.0922, "SLV", 0.38),
        _make_node(
            "TLT", "etf", "iShares 20+ Year Treasury Bond", 38.8977, -77.0329, "TLT", 0.50
        ),
        _make_node(
            "IEF", "etf", "iShares 7-10 Year Treasury Bond", 38.8977, -77.0329, "IEF", 0.55
        ),
        _make_node("UUP", "etf", "Invesco DB US Dollar Index", 38.8936, -77.0147, "UUP", 0.50),
        _make_node("SPY", "etf", "SPDR S&P 500 ETF Trust", 40.7069, -74.0113, "SPY", 0.60),
        _make_node("QQQ", "etf", "Invesco QQQ Trust", 40.7564, -73.9865, "QQQ", 0.52),
    ]
    return tuple(sorted(raw, key=lambda n: n.entity_id))


def _build_edges(node_by_id: Mapping[str, EntityNode]) -> tuple[CausalEdge, ...]:
    """Construct >= 140 provenance-backed, strictly typed causal edges from
    public-domain supply-chain economics (zero historical return calibration).
    """

    def e(
        src: str,
        dst: str,
        channel: CausalChannel,
        weight: float,
        sigma: float,
        rationale: str,
    ) -> CausalEdge:
        if src not in node_by_id:
            raise ValueError(f"Unknown edge src: {src}")
        if dst not in node_by_id:
            raise ValueError(f"Unknown edge dst: {dst}")
        if src == dst:
            raise ValueError(f"Self-loop forbidden: {src}")
        if not (0.0 <= sigma <= 1.0):
            raise ValueError(f"sigma out of [0, 1] for {src}->{dst}: {sigma}")
        if weight == 0.0:
            raise ValueError(f"Zero weight forbidden for {src}->{dst}")
        return CausalEdge(
            src=src,
            dst=dst,
            channel=channel,
            weight=weight,
            substitutability_sigma=sigma,
            slack_buffer_B=node_by_id[dst].slack_buffer_B,
            rationale=rationale,
        )

    raw_edges: list[CausalEdge] = [
        # =====================================================================
        # 1. STRAIT OF HORMUZ (EIA: ~20% global petroleum liquids, ~20% LNG)
        # =====================================================================
        e(
            "CHOKE_HORMUZ",
            "BN_VLCC_TANKER",
            "supply_volume",
            0.58,
            0.15,
            "Gulf crude export stranding & floating-storage absorption tighten VLCC supply.",
        ),
        e(
            "CHOKE_HORMUZ",
            "BN_LNG_LIQ",
            "supply_volume",
            0.54,
            0.12,
            "Qatar/UAE Ras Laffan LNG cargoes transit Hormuz with minimal pipeline bypass.",
        ),
        e(
            "CHOKE_HORMUZ",
            "BN_REFINERY_CRACK",
            "supply_volume",
            0.42,
            0.22,
            "Middle East middle-distillate and crude feedstock losses widen crack spreads.",
        ),
        e(
            "CHOKE_HORMUZ",
            "REG_OPEC_SPARECAP",
            "regulatory_access",
            0.35,
            0.15,
            "Gulf spare capacity is largely stranded behind Hormuz during strait closure.",
        ),
        e(
            "CHOKE_HORMUZ",
            "PORT_SINGAPORE",
            "supply_volume",
            0.26,
            0.35,
            "Eastbound Gulf crude and bunker fuel flows concentrate through Singapore.",
        ),
        e(
            "CHOKE_HORMUZ",
            "BNO",
            "supply_volume",
            0.52,
            0.18,
            "Seaborne Brent benchmark reacts directly to Persian Gulf supply outages.",
        ),
        e(
            "CHOKE_HORMUZ",
            "USO",
            "supply_volume",
            0.46,
            0.24,
            "Global crude fungibility transmits Gulf supply shock directly into WTI.",
        ),
        e(
            "CHOKE_HORMUZ",
            "UGA",
            "input_cost",
            0.24,
            0.25,
            "Crude and product tightness lifts RBOB gasoline wholesale prices.",
        ),
        e(
            "CHOKE_HORMUZ",
            "UNG",
            "supply_volume",
            0.16,
            0.45,
            "Global LNG tightness raises marginal demand for U.S. Henry Hub exports.",
        ),
        e(
            "CHOKE_HORMUZ",
            "CORP_LMT",
            "revenue_demand",
            0.20,
            0.30,
            "Gulf escalation lifts missile-defense and naval-aviation procurement demand.",
        ),
        e(
            "CHOKE_HORMUZ",
            "CORP_RTX",
            "revenue_demand",
            0.22,
            0.30,
            "Interceptor and radar replenishment orders rise during Gulf hostilities.",
        ),
        e(
            "CHOKE_HORMUZ",
            "GLD",
            "risk_off_hedge",
            0.22,
            0.40,
            "Geopolitical conflict and oil-inflation fears drive gold safe-haven demand.",
        ),
        e(
            "CHOKE_HORMUZ",
            "SLV",
            "risk_off_hedge",
            0.14,
            0.45,
            "Precious-metal hedge demand spills into silver during oil-shock escalation.",
        ),
        e(
            "CHOKE_HORMUZ",
            "UUP",
            "liquidity_funding",
            0.16,
            0.45,
            "USD appreciates via safe-haven liquidity demand and energy terms-of-trade.",
        ),
        e(
            "CHOKE_HORMUZ",
            "TLT",
            "risk_off_hedge",
            0.09,
            0.50,
            "Flight-to-safety Treasury bid partially offsets oil-driven inflation risk.",
        ),
        e(
            "CHOKE_HORMUZ",
            "IEF",
            "risk_off_hedge",
            0.10,
            0.50,
            "Intermediate Treasuries absorb defensive rotation on Gulf risk spikes.",
        ),
        e(
            "CHOKE_HORMUZ",
            "SPY",
            "input_cost",
            -0.22,
            0.45,
            "Energy-tax shock and margin compression weigh on broad equity earnings.",
        ),
        e(
            "CHOKE_HORMUZ",
            "QQQ",
            "input_cost",
            -0.18,
            0.48,
            "Stagflation risk raises discount rates on long-duration growth equities.",
        ),
        e(
            "CHOKE_HORMUZ",
            "SMH",
            "input_cost",
            -0.16,
            0.40,
            "Elevated energy costs and macro slowdown weaken global semiconductor demand.",
        ),
        e(
            "CHOKE_HORMUZ",
            "CORP_DAL",
            "input_cost",
            -0.28,
            0.28,
            "Jet fuel is a top airline operating cost with limited short-run hedge cover.",
        ),
        e(
            "CHOKE_HORMUZ",
            "CORP_UAL",
            "input_cost",
            -0.30,
            0.26,
            "Long-haul international routes face jet-fuel spikes and Middle East detours.",
        ),
        # =====================================================================
        # 2. BAB EL-MANDEB & SUEZ (Red Sea / Cape of Good Hope corridor)
        # =====================================================================
        e(
            "CHOKE_BAB_EL_MANDEB",
            "CHOKE_SUEZ",
            "supply_volume",
            0.66,
            0.15,
            "Southern Red Sea threat collapses Suez Canal northbound/southbound transits.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "BN_CONTAINER_FLEET",
            "supply_volume",
            0.55,
            0.20,
            "Cape of Good Hope rerouting adds 10-14 days per voyage, absorbing TEU fleet.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "BN_VLCC_TANKER",
            "supply_volume",
            0.34,
            0.28,
            "Product and crude tankers rerouting around Africa lift global ton-miles.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "BN_DRY_BULK",
            "supply_volume",
            0.28,
            0.32,
            "Grain and dry bulk diversions expand vessel-days and tighten charter supply.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "BN_SUBSEA_CABLE",
            "supply_volume",
            0.36,
            0.18,
            "High density of Europe-Asia cables runs through narrow Red Sea seabed.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "BN_LNG_LIQ",
            "supply_volume",
            0.24,
            0.30,
            "Qatari LNG voyages to Europe lengthen via Cape detour, tightening carriers.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "CORP_LMT",
            "revenue_demand",
            0.14,
            0.35,
            "Maritime escort operations increase naval defense munitions replenishment.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "CORP_RTX",
            "revenue_demand",
            0.16,
            0.35,
            "SM-2/SM-6 air-defense expenditure rises in Red Sea maritime interdiction.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "GLD",
            "risk_off_hedge",
            0.14,
            0.45,
            "Regional escalation and freight-inflation risk lift gold hedge allocation.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "UUP",
            "liquidity_funding",
            0.10,
            0.50,
            "Modest safe-haven USD demand from European trade-route disruption.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "BNO",
            "input_cost",
            0.18,
            0.32,
            "Freight and war-risk insurance premia add to delivered Brent prices.",
        ),
        e(
            "CHOKE_BAB_EL_MANDEB",
            "SPY",
            "input_cost",
            -0.11,
            0.50,
            "Import delays and higher logistics costs modestly pressure margins.",
        ),
        e(
            "CHOKE_SUEZ",
            "PORT_ROTTERDAM",
            "supply_volume",
            0.44,
            0.28,
            "Asia-Europe vessel bunching and arrival delays congest Rotterdam terminals.",
        ),
        e(
            "CHOKE_SUEZ",
            "CHOKE_GIBRALTAR",
            "supply_volume",
            0.25,
            0.40,
            "Diverted Mediterranean traffic reallocates calls across Gibraltar Atlantic lane.",
        ),
        e(
            "CHOKE_SUEZ",
            "BN_CONTAINER_FLEET",
            "supply_volume",
            0.40,
            0.24,
            "Suez closure forces global liner schedule lengthening and equipment scarcity.",
        ),
        e(
            "CHOKE_SUEZ",
            "BN_REFINERY_CRACK",
            "supply_volume",
            0.22,
            0.30,
            "Delayed East-of-Suez diesel and jet arrivals tighten European product stocks.",
        ),
        e(
            "CHOKE_SUEZ",
            "BN_LNG_LIQ",
            "supply_volume",
            0.20,
            0.32,
            "Extended transit times increase LNG floating inventory tied up at sea.",
        ),
        e(
            "CHOKE_SUEZ",
            "BNO",
            "supply_volume",
            0.15,
            0.34,
            "Longer voyages tighten Atlantic-basin prompt crude and product availability.",
        ),
        e(
            "CHOKE_SUEZ",
            "UNG",
            "supply_volume",
            0.09,
            0.48,
            "European gas replacement pulls incremental Atlantic LNG cargoes.",
        ),
        # =====================================================================
        # 3. MALACCA & SINGAPORE (Asia-Pacific energy & container spine)
        # =====================================================================
        e(
            "CHOKE_MALACCA",
            "PORT_SINGAPORE",
            "supply_volume",
            0.62,
            0.20,
            "Malacca transit bottleneck directly impairs Singapore transshipment hub.",
        ),
        e(
            "CHOKE_MALACCA",
            "BN_CONTAINER_FLEET",
            "supply_volume",
            0.42,
            0.24,
            "Sunda/Lombok detour lengthens Asia-Europe and Middle East liner voyages.",
        ),
        e(
            "CHOKE_MALACCA",
            "BN_VLCC_TANKER",
            "supply_volume",
            0.36,
            0.25,
            "East Asian crude imports divert south, absorbing VLCC fleet capacity.",
        ),
        e(
            "CHOKE_MALACCA",
            "BN_DRY_BULK",
            "supply_volume",
            0.30,
            0.30,
            "Iron-ore and coal routes to East Asia face congestion and detour delays.",
        ),
        e(
            "CHOKE_MALACCA",
            "BN_REFINERY_CRACK",
            "supply_volume",
            0.26,
            0.28,
            "Asian crude feedstock delays tighten Singapore and regional crack spreads.",
        ),
        e(
            "CHOKE_MALACCA",
            "BN_LNG_LIQ",
            "supply_volume",
            0.22,
            0.30,
            "North Asian LNG deliveries depend heavily on Malacca transit efficiency.",
        ),
        e(
            "CHOKE_MALACCA",
            "CORP_TSM",
            "input_cost",
            -0.14,
            0.35,
            "Raw chemical/energy shipping delays disrupt East Asian fab logistics.",
        ),
        e(
            "CHOKE_MALACCA",
            "SMH",
            "supply_volume",
            -0.15,
            0.35,
            "Disrupted Asian electronics assembly trade weighs on semiconductor flows.",
        ),
        e(
            "CHOKE_MALACCA",
            "GLD",
            "risk_off_hedge",
            0.14,
            0.45,
            "Indo-Pacific chokepoint crisis elevates global geopolitical risk premium.",
        ),
        e(
            "CHOKE_MALACCA",
            "SPY",
            "input_cost",
            -0.14,
            0.48,
            "Disruption to ~30% of global seaborne trade drags global industrial output.",
        ),
        e(
            "PORT_SINGAPORE",
            "BN_CONTAINER_FLEET",
            "supply_volume",
            0.36,
            0.28,
            "Singapore anchorage queues lock up feeder and mainline container vessels.",
        ),
        e(
            "PORT_SINGAPORE",
            "BN_REFINERY_CRACK",
            "supply_volume",
            0.28,
            0.30,
            "Global bunkering and Asian refining hub disruptions tighten fuel oil/diesel.",
        ),
        e(
            "PORT_SINGAPORE",
            "BOAT",
            "input_cost",
            0.18,
            0.32,
            "Port congestion and bunker-fuel premia elevate global shipping freight rates.",
        ),
        e(
            "PORT_ROTTERDAM",
            "BN_CONTAINER_FLEET",
            "supply_volume",
            0.28,
            0.35,
            "European hub congestion slows container turnaround and chassis availability.",
        ),
        e(
            "PORT_ROTTERDAM",
            "BN_REFINERY_CRACK",
            "supply_volume",
            0.24,
            0.32,
            "ARA refining/storage disruption tightens northwest European distillate cracks.",
        ),
        e(
            "PORT_ROTTERDAM",
            "CORP_MAERSK",
            "input_cost",
            0.14,
            0.35,
            "Tight port capacity lifts congestion surcharges and spot liner freight rates.",
        ),
        # =====================================================================
        # 4. PANAMA CANAL (Drought/lock constraints, USGC-Asia arbitrage)
        # =====================================================================
        e(
            "CHOKE_PANAMA",
            "BN_CONTAINER_FLEET",
            "supply_volume",
            0.38,
            0.30,
            "Draft limits restrict Neo-Panamax loads, diverting cargo via Suez/US rail.",
        ),
        e(
            "CHOKE_PANAMA",
            "BN_DRY_BULK",
            "supply_volume",
            0.40,
            0.28,
            "U.S. Gulf grain shipments reroute around Magellan or Suez, absorbing bulkers.",
        ),
        e(
            "CHOKE_PANAMA",
            "BN_LNG_LIQ",
            "supply_volume",
            0.30,
            0.32,
            "U.S. Gulf Coast LNG carriers detour to Asia, increasing voyage ton-miles.",
        ),
        e(
            "CHOKE_PANAMA",
            "BN_REFINERY_CRACK",
            "supply_volume",
            0.18,
            0.38,
            "Delayed U.S. Gulf refined-product flows tighten Pacific basin diesel supply.",
        ),
        e(
            "CHOKE_PANAMA",
            "BOAT",
            "supply_volume",
            0.26,
            0.30,
            "Auction premia and longer canal detours raise maritime shipping earnings.",
        ),
        e(
            "CHOKE_PANAMA",
            "BDRY",
            "supply_volume",
            0.30,
            0.28,
            "Panamax/Supramax bulk queues and detours directly lift dry-bulk spot rates.",
        ),
        e(
            "CHOKE_PANAMA",
            "UNG",
            "supply_volume",
            -0.08,
            0.52,
            "U.S. LNG export queueing can slightly back up domestic Henry Hub inventory.",
        ),
        e(
            "CHOKE_PANAMA",
            "BNO",
            "input_cost",
            0.10,
            0.42,
            "Higher maritime product-freight spreads lift delivered Atlantic/Pacific crude.",
        ),
        e(
            "CHOKE_PANAMA",
            "UGA",
            "input_cost",
            0.12,
            0.40,
            "U.S. East/West Coast product arbitrage costs rise on canal bottlenecks.",
        ),
        e(
            "CHOKE_PANAMA",
            "GLD",
            "risk_off_hedge",
            0.07,
            0.55,
            "Trade-friction inflation risk modestly supports precious-metal allocation.",
        ),
        e(
            "CHOKE_PANAMA",
            "SPY",
            "input_cost",
            -0.09,
            0.55,
            "North-South American freight delays mildly lift retail/industrial input costs.",
        ),
        # =====================================================================
        # 5. BOSPORUS, BLACK SEA & DANISH STRAITS (Energy, grain, sanctions)
        # =====================================================================
        e(
            "CHOKE_BOSPORUS",
            "BN_GRAIN_EXPORT",
            "supply_volume",
            0.64,
            0.18,
            "Turkish Straits are the sole maritime outlet for Black Sea grain/fertilizer.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "BN_VLCC_TANKER",
            "supply_volume",
            0.36,
            0.26,
            "CPC/Novorossiysk crude delays tighten Suezmax/Aframax and VLCC pool.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "BN_DRY_BULK",
            "supply_volume",
            0.38,
            0.25,
            "Black Sea grain/ore disruptions displace dry-bulk demand to Atlantic origins.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "REG_SANCTIONS_ENERGY",
            "regulatory_access",
            0.34,
            0.25,
            "Black Sea conflict intensifies energy sanctions and insurance enforcement.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "BNO",
            "supply_volume",
            0.28,
            0.28,
            "Black Sea Kazakh/Russian crude disruption removes prompt European barrels.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "USO",
            "supply_volume",
            0.22,
            0.32,
            "Global crude balancing transmits Black Sea shortfall to WTI pricing.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "UNG",
            "supply_volume",
            0.18,
            0.40,
            "European gas-supply risk boosts demand for substitute U.S. LNG exports.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "CORP_LMT",
            "revenue_demand",
            0.18,
            0.32,
            "Eastern European conflict elevates NATO defense-system orders.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "CORP_RTX",
            "revenue_demand",
            0.17,
            0.32,
            "Air-defense and artillery munitions demand expands during Black Sea crises.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "GLD",
            "risk_off_hedge",
            0.16,
            0.45,
            "War-risk and food/energy inflation lift gold defensive demand.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "UUP",
            "liquidity_funding",
            0.12,
            0.48,
            "European growth drag and conflict risk favor USD liquidity.",
        ),
        e(
            "CHOKE_BOSPORUS",
            "SPY",
            "input_cost",
            -0.13,
            0.50,
            "Commodity/food inflation and geopolitical risk compress equity multiples.",
        ),
        e(
            "CHOKE_DANISH_STRAITS",
            "BN_VLCC_TANKER",
            "supply_volume",
            0.32,
            0.30,
            "Baltic crude export exit restrictions redirect tanker routing & shadow fleet.",
        ),
        e(
            "CHOKE_DANISH_STRAITS",
            "BN_GRAIN_EXPORT",
            "supply_volume",
            0.26,
            0.35,
            "Baltic fertilizer/grain cargoes face tighter northern European exit capacity.",
        ),
        e(
            "CHOKE_DANISH_STRAITS",
            "REG_SANCTIONS_ENERGY",
            "regulatory_access",
            0.28,
            0.30,
            "Baltic maritime inspections enforce G7/EU oil price-cap compliance.",
        ),
        e(
            "CHOKE_DANISH_STRAITS",
            "BNO",
            "supply_volume",
            0.18,
            0.35,
            "Baltic crude export friction tightens northwest European benchmark supply.",
        ),
        e(
            "CHOKE_GIBRALTAR",
            "BN_CONTAINER_FLEET",
            "supply_volume",
            0.24,
            0.40,
            "Western Mediterranean gateway congestion slows Transatlantic-Med loops.",
        ),
        e(
            "CHOKE_GIBRALTAR",
            "BN_LNG_LIQ",
            "supply_volume",
            0.16,
            0.42,
            "Mediterranean LNG import terminals rely on Gibraltar transit access.",
        ),
        e(
            "CHOKE_GIBRALTAR",
            "PORT_ROTTERDAM",
            "supply_volume",
            0.20,
            0.42,
            "Med-North Europe feeder disruption shifts cargo burden onto Rotterdam.",
        ),
        # =====================================================================
        # 6. TAIWAN STRAIT & KAOHSIUNG (Foundry concentration + global trade)
        # =====================================================================
        e(
            "CHOKE_TAIWAN_STRAIT",
            "PORT_KAOHSIUNG",
            "supply_volume",
            0.72,
            0.08,
            "Taiwan's primary deep-water export port shuts down under strait blockade.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "CORP_TSM",
            "supply_volume",
            -0.70,
            0.06,
            "Overwhelming concentration of leading-edge wafer fabs lies inside Taiwan.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "BN_COWOS_PKG",
            "supply_volume",
            0.66,
            0.06,
            "Global CoWoS advanced packaging capacity is concentrated in Taiwan.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "BN_HBM_MEM",
            "supply_volume",
            0.34,
            0.14,
            "Adjacent East Asian shipping/air-freight risk tightens Korean HBM logistics.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "BN_CONTAINER_FLEET",
            "supply_volume",
            0.46,
            0.18,
            "Nearly half of global container fleet transits Taiwan Strait trade lanes.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "BN_SUBSEA_CABLE",
            "supply_volume",
            0.42,
            0.15,
            "Dense trans-Pacific subsea cable corridors traverse the Taiwan Strait.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "CHOKE_MALACCA",
            "supply_volume",
            0.22,
            0.30,
            "East Asian conflict reroutes tanker and liner traffic across Malacca.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "CORP_LMT",
            "revenue_demand",
            0.30,
            0.22,
            "Indo-Pacific crisis drives multi-year air, missile, and naval procurement.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "CORP_RTX",
            "revenue_demand",
            0.28,
            0.22,
            "Missile-defense and sensor orders surge in a Taiwan Strait contingency.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "GLD",
            "risk_off_hedge",
            0.32,
            0.35,
            "Major-power conflict shock triggers sharp flight into monetary gold.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "SLV",
            "risk_off_hedge",
            0.16,
            0.42,
            "Safe-haven demand lifts silver despite electronics-volume headwinds.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "TLT",
            "risk_off_hedge",
            0.24,
            0.42,
            "Global growth shock and risk-off panic push capital into long Treasuries.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "IEF",
            "risk_off_hedge",
            0.22,
            0.45,
            "Intermediate Treasuries absorb institutional de-risking flows.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "UUP",
            "liquidity_funding",
            0.26,
            0.40,
            "Acute global USD funding scramble strengthens the dollar index.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "BNO",
            "risk_off_hedge",
            0.12,
            0.40,
            "Asian maritime war-risk insurance adds a modest energy risk premium.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "CORP_DAL",
            "input_cost",
            -0.20,
            0.32,
            "Trans-Pacific airspace closures and higher fuel prices hurt long-haul carriers.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "CORP_UAL",
            "input_cost",
            -0.26,
            0.28,
            "United has the largest U.S. airline trans-Pacific route exposure.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "SPY",
            "risk_off_hedge",
            -0.28,
            0.38,
            "Systemic tech and global-trade shock reprices broad equity risk premia.",
        ),
        e(
            "CHOKE_TAIWAN_STRAIT",
            "QQQ",
            "revenue_demand",
            -0.34,
            0.28,
            "Megacap tech earnings depend critically on Taiwan semiconductor hardware.",
        ),
        e(
            "PORT_KAOHSIUNG",
            "CORP_TSM",
            "supply_volume",
            -0.32,
            0.20,
            "Port outage delays specialty chemicals, wafers, and equipment shipments.",
        ),
        e(
            "PORT_KAOHSIUNG",
            "BN_COWOS_PKG",
            "supply_volume",
            0.28,
            0.18,
            "Kaohsiung logistics halts impede inter-fab substrate and packaging transfers.",
        ),
        e(
            "PORT_KAOHSIUNG",
            "BOAT",
            "supply_volume",
            0.16,
            0.32,
            "Taiwan export-port closure displaces vessel schedules and lifts Asia rates.",
        ),
        # =====================================================================
        # 7. REGULATORY REGIMES (BIS, Energy Sanctions, OPEC+ Spare Cap)
        # =====================================================================
        e(
            "REG_US_BIS",
            "BN_EUV_LITHO",
            "regulatory_access",
            0.62,
            0.05,
            "U.S. BIS FDPR/EAR rules restrict advanced EUV/DUV tool shipments to China.",
        ),
        e(
            "REG_US_BIS",
            "BN_COWOS_PKG",
            "regulatory_access",
            0.30,
            0.12,
            "AI chip export caps restrict packaged-accelerator delivery destinations.",
        ),
        e(
            "REG_US_BIS",
            "BN_HBM_MEM",
            "regulatory_access",
            0.34,
            0.14,
            "BIS rules extend export licensing limits to advanced HBM memory stacks.",
        ),
        e(
            "REG_US_BIS",
            "CORP_ASML",
            "regulatory_access",
            -0.38,
            0.12,
            "Tool export curbs directly reduce ASML's addressable China foundry sales.",
        ),
        e(
            "REG_US_BIS",
            "CORP_NVDA",
            "regulatory_access",
            -0.34,
            0.18,
            "Advanced AI GPU licensing caps curtail high-margin China datacenter revenue.",
        ),
        e(
            "REG_US_BIS",
            "CORP_AMD",
            "regulatory_access",
            -0.28,
            0.22,
            "Accelerator export curbs reduce China AI GPU market access for AMD.",
        ),
        e(
            "REG_US_BIS",
            "CORP_AVGO",
            "regulatory_access",
            -0.22,
            0.26,
            "Export controls constrain custom ASIC/networking sales to restricted entities.",
        ),
        e(
            "REG_US_BIS",
            "CORP_MU",
            "regulatory_access",
            -0.20,
            0.24,
            "Memory export restrictions & retaliatory reviews cut China DRAM revenue.",
        ),
        e(
            "REG_US_BIS",
            "CORP_INTC",
            "regulatory_access",
            -0.16,
            0.28,
            "Export license revocations impair Intel CPU/accelerator shipments to China.",
        ),
        e(
            "REG_US_BIS",
            "CORP_LMT",
            "regulatory_access",
            0.09,
            0.40,
            "Strategic tech-decoupling policy reinforces domestic defense-tech spend.",
        ),
        e(
            "REG_US_BIS",
            "GLD",
            "risk_off_hedge",
            0.08,
            0.50,
            "Trade/export-control escalation reinforces sovereign gold diversification.",
        ),
        e(
            "REG_US_BIS",
            "UUP",
            "liquidity_funding",
            0.07,
            0.52,
            "Tariff/export-restriction posture slightly supports USD vs trade peers.",
        ),
        e(
            "REG_US_BIS",
            "TLT",
            "risk_off_hedge",
            0.06,
            0.55,
            "Risk-off tech rotation creates mild bid for long-duration Treasuries.",
        ),
        e(
            "REG_US_BIS",
            "IEF",
            "risk_off_hedge",
            0.06,
            0.55,
            "Intermediate Treasuries benefit modestly from growth-sector de-risking.",
        ),
        e(
            "REG_US_BIS",
            "QQQ",
            "regulatory_access",
            -0.16,
            0.35,
            "Tech index bears direct valuation pressure from export-control tightening.",
        ),
        e(
            "REG_US_BIS",
            "SPY",
            "regulatory_access",
            -0.08,
            0.50,
            "Large-cap tech weight transmits semiconductor restriction drag into S&P 500.",
        ),
        e(
            "REG_SANCTIONS_ENERGY",
            "BN_VLCC_TANKER",
            "regulatory_access",
            0.32,
            0.28,
            "Sanctions split global fleet into compliant vs shadow tankers, tightening pool.",
        ),
        e(
            "REG_SANCTIONS_ENERGY",
            "BNO",
            "regulatory_access",
            0.26,
            0.30,
            "Sanctioned crude redirection increases Atlantic Brent benchmark tightness.",
        ),
        e(
            "REG_SANCTIONS_ENERGY",
            "USO",
            "regulatory_access",
            0.22,
            0.34,
            "Higher non-sanctioned barrel demand lifts U.S. WTI benchmark.",
        ),
        e(
            "REG_SANCTIONS_ENERGY",
            "UNG",
            "regulatory_access",
            0.16,
            0.40,
            "Russian pipeline/LNG sanctions lift global demand for U.S. gas cargoes.",
        ),
        e(
            "REG_OPEC_SPARECAP",
            "BNO",
            "supply_volume",
            0.36,
            0.25,
            "Shrinking OPEC+ spare production buffer reduces shock-absorption capacity.",
        ),
        e(
            "REG_OPEC_SPARECAP",
            "USO",
            "supply_volume",
            0.32,
            0.28,
            "Tighter global spare capacity raises upside oil-price convexity for WTI.",
        ),
        e(
            "REG_OPEC_SPARECAP",
            "CORP_XOM",
            "revenue_demand",
            0.18,
            0.35,
            "Non-OPEC integrated majors capture margin upside when spare cap tightens.",
        ),
        e(
            "REG_OPEC_SPARECAP",
            "CORP_CVX",
            "revenue_demand",
            0.18,
            0.35,
            "Tight global crude balance expands Permian/upstream cash flows for Chevron.",
        ),
        # =====================================================================
        # 8. PHYSICAL BOTTLENECKS -> CORPORATES & ETFs
        # =====================================================================
        # --- Semiconductor bottlenecks (low sigma -> high amplification) ---
        e(
            "BN_EUV_LITHO",
            "CORP_TSM",
            "supply_volume",
            -0.38,
            0.06,
            "Leading-edge N3/N2 wafer capacity depends solely on EUV tool deliveries.",
        ),
        e(
            "BN_EUV_LITHO",
            "CORP_INTC",
            "supply_volume",
            -0.30,
            0.10,
            "Intel Foundry node roadmap requires timely high-NA EUV tool availability.",
        ),
        e(
            "BN_EUV_LITHO",
            "CORP_MU",
            "supply_volume",
            -0.22,
            0.18,
            "Advanced DRAM nodes depend on EUV lithography supply continuity.",
        ),
        e(
            "BN_EUV_LITHO",
            "BN_COWOS_PKG",
            "supply_volume",
            0.26,
            0.12,
            "Front-end EUV constraints propagate downstream to leading-edge packaging.",
        ),
        e(
            "BN_EUV_LITHO",
            "CORP_ASML",
            "supply_volume",
            -0.26,
            0.08,
            "EUV optic/export bottlenecks delay ASML revenue recognition & shipments.",
        ),
        e(
            "BN_COWOS_PKG",
            "CORP_NVDA",
            "supply_volume",
            -0.52,
            0.08,
            "AI GPU output is directly gated by TSMC CoWoS interposer capacity.",
        ),
        e(
            "BN_COWOS_PKG",
            "CORP_AMD",
            "supply_volume",
            -0.42,
            0.12,
            "AMD Instinct AI accelerators compete for scarce CoWoS packaging slots.",
        ),
        e(
            "BN_COWOS_PKG",
            "CORP_AVGO",
            "supply_volume",
            -0.34,
            0.15,
            "Custom hyperscaler AI ASICs rely critically on CoWoS-S/L packaging.",
        ),
        e(
            "BN_COWOS_PKG",
            "BN_HBM_MEM",
            "supply_volume",
            0.24,
            0.16,
            "CoWoS bottlenecks disrupt synchronization and pull-through of HBM stacks.",
        ),
        e(
            "BN_HBM_MEM",
            "CORP_NVDA",
            "supply_volume",
            -0.38,
            0.12,
            "Every flagship AI accelerator requires multi-stack HBM3e/HBM4 memory.",
        ),
        e(
            "BN_HBM_MEM",
            "CORP_AMD",
            "supply_volume",
            -0.32,
            0.15,
            "Memory-bandwidth-intensive MI300+ accelerators stall on HBM shortages.",
        ),
        e(
            "BN_HBM_MEM",
            "CORP_MU",
            "supply_volume",
            -0.18,
            0.20,
            "HBM supply chain stress disrupts packaging/material yield vs price benefit.",
        ),
        e(
            "BN_SUBSEA_CABLE",
            "CORP_AVGO",
            "input_cost",
            -0.14,
            0.35,
            "Intercontinental optical/switching buildouts face repair-ship delays.",
        ),
        e(
            "BN_SUBSEA_CABLE",
            "QQQ",
            "supply_volume",
            -0.14,
            0.38,
            "Hyperscaler cloud traffic & latency depend on redundant subsea fiber links.",
        ),
        e(
            "BN_SUBSEA_CABLE",
            "SPY",
            "liquidity_funding",
            -0.08,
            0.50,
            "Cross-border settlement and enterprise comms suffer minor disruption drag.",
        ),
        # --- Energy & Maritime bottlenecks ---
        e(
            "BN_VLCC_TANKER",
            "BOAT",
            "supply_volume",
            0.40,
            0.20,
            "Tight VLCC supply drives sharp crude tanker charter-rate appreciation.",
        ),
        e(
            "BN_VLCC_TANKER",
            "BNO",
            "input_cost",
            0.22,
            0.30,
            "Higher VLCC freight rates expand landed crude cost differentials.",
        ),
        e(
            "BN_VLCC_TANKER",
            "USO",
            "input_cost",
            0.16,
            0.35,
            "Global tanker scarcity feeds marginal barrel-delivery cost into WTI.",
        ),
        e(
            "BN_VLCC_TANKER",
            "CORP_SHEL",
            "revenue_demand",
            0.12,
            0.38,
            "Integrated energy trading desks capture arbitrage volatility on tight tonnage.",
        ),
        e(
            "BN_LNG_LIQ",
            "UNG",
            "supply_volume",
            0.26,
            0.34,
            "Global liquefaction bottlenecks tighten marginal natural gas balances.",
        ),
        e(
            "BN_LNG_LIQ",
            "CORP_SHEL",
            "revenue_demand",
            0.22,
            0.30,
            "Shell is a dominant global LNG trader profiting from cargo scarcity spreads.",
        ),
        e(
            "BN_LNG_LIQ",
            "CORP_XOM",
            "revenue_demand",
            0.12,
            0.38,
            "Exxon's global LNG portfolio benefits from wide TTF/JKM-Henry Hub spreads.",
        ),
        e(
            "BN_REFINERY_CRACK",
            "UGA",
            "supply_volume",
            0.44,
            0.22,
            "Refinery utilization bottlenecks push gasoline crack spreads directly higher.",
        ),
        e(
            "BN_REFINERY_CRACK",
            "CORP_XOM",
            "revenue_demand",
            0.20,
            0.32,
            "Large U.S. Gulf complex refineries capture wide middle-distillate cracks.",
        ),
        e(
            "BN_REFINERY_CRACK",
            "CORP_CVX",
            "revenue_demand",
            0.18,
            0.34,
            "Refining segment earnings expand on tight diesel/gasoline margins.",
        ),
        e(
            "BN_REFINERY_CRACK",
            "CORP_DAL",
            "input_cost",
            -0.26,
            0.26,
            "Jet fuel crack spreads move tightly with distillate refining tightness.",
        ),
        e(
            "BN_REFINERY_CRACK",
            "CORP_UAL",
            "input_cost",
            -0.28,
            0.24,
            "Elevated jet-crack costs squeeze unhedged international airline margins.",
        ),
        e(
            "BN_CONTAINER_FLEET",
            "CORP_MAERSK",
            "supply_volume",
            0.48,
            0.20,
            "Tight global TEU capacity lifts contract and spot liner freight rates.",
        ),
        e(
            "BN_CONTAINER_FLEET",
            "BOAT",
            "supply_volume",
            0.42,
            0.22,
            "Container liner earnings represent a core weight in global shipping ETF.",
        ),
        e(
            "BN_DRY_BULK",
            "BDRY",
            "supply_volume",
            0.58,
            0.16,
            "Capesize/Panamax/Supramax fleet tightness directly drives BDRY freight futures.",
        ),
        e(
            "BN_DRY_BULK",
            "BOAT",
            "supply_volume",
            0.22,
            0.30,
            "Dry-bulk charter-rate surges lift diversified maritime equities.",
        ),
        e(
            "BN_GRAIN_EXPORT",
            "BN_DRY_BULK",
            "supply_volume",
            0.34,
            0.28,
            "Grain origin substitution (Black Sea -> Americas/Australia) adds ton-miles.",
        ),
        e(
            "BN_GRAIN_EXPORT",
            "BDRY",
            "supply_volume",
            0.26,
            0.30,
            "Longer-haul agricultural cargoes raise Panamax and Supramax freight rates.",
        ),
        e(
            "BN_GRAIN_EXPORT",
            "GLD",
            "risk_off_hedge",
            0.12,
            0.48,
            "Food-inflation shock adds incremental inflation-hedge demand for gold.",
        ),
        e(
            "BN_GRAIN_EXPORT",
            "SPY",
            "input_cost",
            -0.08,
            0.55,
            "Food-price inflation reduces discretionary consumer purchasing power.",
        ),
        # =====================================================================
        # 9. COMMODITY / ENERGY BENCHMARKS -> CORPORATES & SECTOR ETFs
        # =====================================================================
        e(
            "BNO",
            "CORP_SHEL",
            "revenue_demand",
            0.32,
            0.30,
            "Shell's upstream/integrated realization tracks global Brent closely.",
        ),
        e(
            "BNO",
            "CORP_XOM",
            "revenue_demand",
            0.26,
            0.34,
            "Exxon's global liquids realizations move with Brent crude prices.",
        ),
        e(
            "BNO",
            "CORP_CVX",
            "revenue_demand",
            0.28,
            0.32,
            "Chevron's Brent-linked international production drives upstream cash flow.",
        ),
        e(
            "BNO",
            "XLE",
            "revenue_demand",
            0.24,
            0.35,
            "Global crude oil repricing lifts U.S. energy sector earnings expectations.",
        ),
        e(
            "BNO",
            "XOP",
            "revenue_demand",
            0.28,
            0.32,
            "Exploration & production equity beta is leveraged to crude realizations.",
        ),
        e(
            "BNO",
            "OIH",
            "revenue_demand",
            0.24,
            0.34,
            "Higher Brent sustains upstream capex and oilfield-service rig demand.",
        ),
        e(
            "USO",
            "CORP_XOM",
            "revenue_demand",
            0.22,
            0.36,
            "Permian WTI realizations flow directly into Exxon upstream revenue.",
        ),
        e(
            "USO",
            "CORP_CVX",
            "revenue_demand",
            0.22,
            0.36,
            "Chevron Permian/U.S. liquids earnings track front-month WTI.",
        ),
        e(
            "USO",
            "XLE",
            "revenue_demand",
            0.24,
            0.35,
            "WTI crude price changes drive large-cap U.S. energy sector multiples.",
        ),
        e(
            "USO",
            "XOP",
            "revenue_demand",
            0.32,
            0.30,
            "U.S. shale E&Ps exhibit high operating leverage to WTI crude.",
        ),
        e(
            "USO",
            "OIH",
            "revenue_demand",
            0.28,
            0.32,
            "WTI incentives drive North American completion and drilling activity.",
        ),
        e(
            "USO",
            "CORP_DAL",
            "input_cost",
            -0.18,
            0.34,
            "Crude input price passes directly into airline jet-fuel cost curves.",
        ),
        e(
            "USO",
            "CORP_UAL",
            "input_cost",
            -0.18,
            0.34,
            "Higher crude elevates fuel expense across United's global fleet.",
        ),
        e(
            "UNG",
            "XOP",
            "revenue_demand",
            0.14,
            0.40,
            "Gas-weighted U.S. E&Ps represent a meaningful share of XOP holdings.",
        ),
        e(
            "UGA",
            "XLE",
            "revenue_demand",
            0.12,
            0.40,
            "Integrated majors capture downstream margins when gasoline prices rally.",
        ),
        # =====================================================================
        # 10. CORPORATE -> CORPORATE (Supply-chain & co-movement edges)
        # =====================================================================
        e(
            "CORP_TSM",
            "CORP_NVDA",
            "supply_volume",
            0.44,
            0.08,
            "NVIDIA flagship GPUs are manufactured exclusively at TSMC leading nodes.",
        ),
        e(
            "CORP_TSM",
            "CORP_AMD",
            "supply_volume",
            0.40,
            0.12,
            "AMD Ryzen/EPYC/Instinct compute dies rely predominantly on TSMC fabs.",
        ),
        e(
            "CORP_TSM",
            "CORP_AVGO",
            "supply_volume",
            0.34,
            0.16,
            "Broadcom custom AI ASICs and high-speed switches depend on TSMC wafers.",
        ),
        e(
            "CORP_TSM",
            "CORP_ASML",
            "revenue_demand",
            0.24,
            0.18,
            "TSMC is ASML's largest single EUV lithography customer by capex.",
        ),
        e(
            "CORP_TSM",
            "CORP_MU",
            "revenue_demand",
            0.16,
            0.30,
            "HBM demand co-moves with TSMC advanced AI accelerator wafer output.",
        ),
        e(
            "CORP_TSM",
            "CORP_INTC",
            "revenue_demand",
            -0.08,
            0.40,
            "Modest domestic foundry substitution offset when offshore fabs are disrupted.",
        ),
        e(
            "CORP_TSM",
            "BN_COWOS_PKG",
            "supply_volume",
            -0.22,
            0.10,
            "TSMC fab outages tighten global CoWoS packaging availability further.",
        ),
        e(
            "CORP_ASML",
            "BN_EUV_LITHO",
            "supply_volume",
            -0.24,
            0.06,
            "ASML delivery interruptions worsen sole-source EUV lithography scarcity.",
        ),
        e(
            "CORP_MU",
            "CORP_NVDA",
            "supply_volume",
            0.18,
            0.24,
            "Qualified HBM supply from Micron supports NVIDIA accelerator ramps.",
        ),
        # =====================================================================
        # 11. CORPORATE -> ETF (Constituent & industry-transmission weights)
        # =====================================================================
        e(
            "CORP_TSM",
            "SMH",
            "revenue_demand",
            0.24,
            0.15,
            "TSM is a top-weight holding and structural bellwether for SMH.",
        ),
        e(
            "CORP_TSM",
            "SOXX",
            "revenue_demand",
            0.18,
            0.20,
            "TSM ADR and foundry revenue ripple across SOXX constituents.",
        ),
        e(
            "CORP_NVDA",
            "SMH",
            "revenue_demand",
            0.28,
            0.16,
            "NVIDIA holds the largest constituent weight in the SMH ETF.",
        ),
        e(
            "CORP_NVDA",
            "SOXX",
            "revenue_demand",
            0.22,
            0.20,
            "NVIDIA is a core benchmark weight inside SOXX.",
        ),
        e(
            "CORP_NVDA",
            "QQQ",
            "revenue_demand",
            0.16,
            0.30,
            "Megacap AI leadership gives NVIDIA substantial Nasdaq-100 index impact.",
        ),
        e(
            "CORP_AMD",
            "SMH",
            "revenue_demand",
            0.14,
            0.26,
            "AMD is a top-ten CPU/GPU constituent in SMH.",
        ),
        e(
            "CORP_AMD",
            "SOXX",
            "revenue_demand",
            0.16,
            0.25,
            "AMD represents a core capped weight in SOXX.",
        ),
        e(
            "CORP_AVGO",
            "SMH",
            "revenue_demand",
            0.16,
            0.25,
            "Broadcom is a top-three networking/ASIC holding in SMH.",
        ),
        e(
            "CORP_AVGO",
            "SOXX",
            "revenue_demand",
            0.18,
            0.24,
            "Broadcom is a major top-five constituent in SOXX.",
        ),
        e(
            "CORP_AVGO",
            "QQQ",
            "revenue_demand",
            0.12,
            0.35,
            "Broadcom contributes meaningfully to Nasdaq-100 technology weight.",
        ),
        e(
            "CORP_ASML",
            "SMH",
            "revenue_demand",
            0.16,
            0.22,
            "ASML is a flagship wafer-fab equipment constituent of SMH.",
        ),
        e(
            "CORP_ASML",
            "SOXX",
            "revenue_demand",
            0.12,
            0.28,
            "ASML capital-equipment orders signal broader SOXX fab-cycle health.",
        ),
        e(
            "CORP_MU",
            "SMH",
            "revenue_demand",
            0.10,
            0.30,
            "Micron reflects DRAM/HBM cycle contribution inside SMH.",
        ),
        e(
            "CORP_MU",
            "SOXX",
            "revenue_demand",
            0.14,
            0.28,
            "Micron is a core U.S. memory constituent inside SOXX.",
        ),
        e(
            "CORP_INTC",
            "SMH",
            "revenue_demand",
            0.09,
            0.32,
            "Intel remains an index constituent in global semiconductor ETFs.",
        ),
        e(
            "CORP_INTC",
            "SOXX",
            "revenue_demand",
            0.12,
            0.30,
            "Intel holds direct weight in the U.S.-tilted SOXX benchmark.",
        ),
        e(
            "CORP_XOM",
            "XLE",
            "revenue_demand",
            0.32,
            0.22,
            "Exxon Mobil is the largest single weight inside XLE (~22%).",
        ),
        e(
            "CORP_CVX",
            "XLE",
            "revenue_demand",
            0.26,
            0.25,
            "Chevron is the second-largest constituent inside XLE (~16%).",
        ),
        e(
            "CORP_SHEL",
            "XLE",
            "revenue_demand",
            0.10,
            0.40,
            "Global integrated-major sentiment transmits across Shell and XLE.",
        ),
        e(
            "CORP_XOM",
            "OIH",
            "revenue_demand",
            0.14,
            0.38,
            "Major upstream cash flows fund oilfield-service capital budgets.",
        ),
        e(
            "CORP_CVX",
            "OIH",
            "revenue_demand",
            0.12,
            0.38,
            "Chevron upstream drilling spend supports oilfield-service backlogs.",
        ),
        e(
            "CORP_MAERSK",
            "BOAT",
            "revenue_demand",
            0.28,
            0.24,
            "Maersk is a bellwether holding and rate-cycle proxy for BOAT.",
        ),
        e(
            "CORP_LMT",
            "ITA",
            "revenue_demand",
            0.28,
            0.22,
            "Lockheed Martin is a top-weight prime contractor inside ITA.",
        ),
        e(
            "CORP_RTX",
            "ITA",
            "revenue_demand",
            0.32,
            0.20,
            "RTX holds one of the largest aerospace/defense weights inside ITA.",
        ),
        e(
            "CORP_DAL",
            "JETS",
            "revenue_demand",
            0.28,
            0.22,
            "Delta is a top-tier anchor constituent inside the JETS ETF.",
        ),
        e(
            "CORP_UAL",
            "JETS",
            "revenue_demand",
            0.28,
            0.22,
            "United Airlines is a top-tier anchor constituent inside the JETS ETF.",
        ),
        # =====================================================================
        # 12. CROSS-ASSET MACRO, LIQUIDITY & RISK-OFF TRANSMISSION
        # =====================================================================
        e(
            "SMH",
            "QQQ",
            "revenue_demand",
            0.22,
            0.30,
            "Semiconductor cycle drives substantial earnings weight inside Nasdaq-100.",
        ),
        e(
            "SOXX",
            "SPY",
            "revenue_demand",
            0.12,
            0.45,
            "Semiconductor supply constraints ripple into broad S&P 500 tech/auto.",
        ),
        e(
            "QQQ",
            "SPY",
            "revenue_demand",
            0.26,
            0.35,
            "Megacap tech represents roughly one-third of S&P 500 market cap.",
        ),
        e(
            "GLD",
            "SLV",
            "risk_off_hedge",
            0.26,
            0.35,
            "Monetary safe-haven flows in gold spill proportionally into silver.",
        ),
        e(
            "TLT",
            "IEF",
            "liquidity_funding",
            0.22,
            0.45,
            "Duration curve co-movement links long-end and belly Treasury ETFs.",
        ),
        e(
            "UUP",
            "SLV",
            "liquidity_funding",
            -0.08,
            0.55,
            "Stronger USD creates modest currency-denomination headwind for silver.",
        ),
    ]
    return tuple(
        sorted(
            raw_edges,
            key=lambda ed: (ed.src, ed.dst, ed.channel, ed.rationale),
        )
    )


def compute_graph_hash(
    nodes: Collection[EntityNode],
    edges: Collection[CausalEdge],
) -> str:
    """Deterministic SHA-256 hex digest over sorted nodes and sorted edges."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "nodes": sorted(
            (n.to_dict() for n in nodes),
            key=lambda d: str(d["entity_id"]),
        ),
        "edges": sorted(
            (ed.to_dict() for ed in edges),
            key=lambda d: (str(d["src"]), str(d["dst"]), str(d["channel"]), str(d["rationale"])),
        ),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_spectral_radius(mat: sp.csr_matrix) -> float:
    """Compute exact dominant eigenvalue magnitude ``rho(W_eff)``."""
    n = int(mat.shape[0])
    if n == 0 or mat.nnz == 0:
        return 0.0
    if n <= 256:
        eigvals = np.linalg.eigvals(mat.toarray())
        rho = float(np.max(np.abs(eigvals))) if eigvals.size > 0 else 0.0
        return rho if math.isfinite(rho) else 0.0
    vals = spla.eigs(mat, k=1, which="LM", return_eigenvectors=False, tol=1e-9)
    rho_sparse = float(np.max(np.abs(vals))) if len(vals) > 0 else 0.0
    return rho_sparse if math.isfinite(rho_sparse) else 0.0


def _solve_neumann_cross_check(
    gamma_w: sp.csr_matrix,
    s0: np.ndarray[Any, np.dtype[np.float64]],
    *,
    max_iter: int = NEUMANN_MAX_ITER,
    tol: float = NEUMANN_TOL,
) -> tuple[np.ndarray[Any, np.dtype[np.float64]], int]:
    """Compute convergent Neumann series ``sum_{k=0}^{K} (gamma * W_eff)^k s_0``."""
    x = s0.copy()
    term = s0.copy()
    iters = 0
    if gamma_w.nnz == 0 or float(np.linalg.norm(term)) == 0.0:
        return x, 0
    for k in range(1, max_iter + 1):
        iters = k
        term = gamma_w @ term
        x += term
        if float(np.linalg.norm(term)) < tol:
            break
    return x, iters


def _extract_top_paths(
    active_edges: list[tuple[CausalEdge, float]],
    node_to_idx: Mapping[str, int],
    initial_shocks: Mapping[str, float],
    gamma_eff: float,
    *,
    top_k: int = 8,
    max_depth: int = 4,
    beam_width: int = 80,
) -> list[dict[str, Any]]:
    """Bounded deterministic beam search returning top-K attributed causal paths."""
    adj: dict[str, list[tuple[CausalEdge, float]]] = {}
    for edge, w_eff in active_edges:
        if abs(w_eff) > 0.0:
            adj.setdefault(edge.src, []).append((edge, w_eff))
    for lst in adj.values():
        lst.sort(key=lambda item: (-abs(item[1]), item[0].dst, item[0].channel))

    frontier: list[tuple[str, str, tuple[str, ...], tuple[dict[str, Any], ...], float]] = []
    for src_id, shock_val in sorted(initial_shocks.items()):
        if src_id in node_to_idx and abs(shock_val) > 0.0:
            frontier.append((src_id, src_id, (src_id,), (), float(shock_val)))

    completed: list[dict[str, Any]] = []
    for _depth in range(max_depth):
        if not frontier:
            break
        nxt_frontier: list[
            tuple[str, str, tuple[str, ...], tuple[dict[str, Any], ...], float]
        ] = []
        for origin, cur, visited, hops, contrib in frontier:
            for edge, w_eff in adj.get(cur, ()):
                if edge.dst in visited:
                    continue
                hop_contrib = contrib * (gamma_eff * w_eff)
                if abs(hop_contrib) < 1e-10:
                    continue
                hop_dict: dict[str, Any] = {
                    "src": edge.src,
                    "dst": edge.dst,
                    "channel": edge.channel,
                    "weight": round(edge.weight, 6),
                    "substitutability_sigma": round(edge.substitutability_sigma, 4),
                    "slack_buffer_B": round(edge.slack_buffer_B, 4),
                    "effective_weight": round(w_eff, 8),
                    "contribution": round(hop_contrib, 8),
                    "rationale": edge.rationale,
                }
                new_hops = (*hops, hop_dict)
                completed.append(
                    {
                        "source": origin,
                        "target": edge.dst,
                        "depth": len(new_hops),
                        "total_contribution": round(hop_contrib, 8),
                        "hops": list(new_hops),
                    }
                )
                nxt_frontier.append(
                    (origin, edge.dst, (*visited, edge.dst), new_hops, hop_contrib)
                )
        nxt_frontier.sort(
            key=lambda item: (
                -abs(item[4]),
                item[0],
                item[1],
                tuple(str(h["src"]) + "->" + str(h["dst"]) for h in item[3]),
            )
        )
        frontier = nxt_frontier[:beam_width]

    completed.sort(
        key=lambda item: (
            -abs(float(item["total_contribution"])),
            str(item["source"]),
            str(item["target"]),
            int(item["depth"]),
        )
    )
    return completed[:top_k]


class LeontiefV5Graph:
    """Frozen structural Leontief shock propagation graph (``rustworkx`` + CSR)."""

    def __init__(
        self,
        nodes: tuple[EntityNode, ...],
        edges: tuple[CausalEdge, ...],
    ) -> None:
        self.nodes: tuple[EntityNode, ...] = tuple(sorted(nodes, key=lambda n: n.entity_id))
        self.edges: tuple[CausalEdge, ...] = tuple(
            sorted(edges, key=lambda ed: (ed.src, ed.dst, ed.channel, ed.rationale))
        )
        self.node_by_id: dict[str, EntityNode] = {n.entity_id: n for n in self.nodes}
        self.idx_to_node: tuple[str, ...] = tuple(n.entity_id for n in self.nodes)
        self.node_to_idx: dict[str, int] = {eid: i for i, eid in enumerate(self.idx_to_node)}
        self.graph_hash: str = compute_graph_hash(self.nodes, self.edges)

        # Build rustworkx PyDiGraph representation
        self.rx_graph: rx.PyDiGraph[dict[str, Any], dict[str, Any]] = rx.PyDiGraph(multigraph=True)
        rx_indices: dict[str, int] = {}
        for node in self.nodes:
            rx_indices[node.entity_id] = self.rx_graph.add_node(node.to_dict())
        for edge in self.edges:
            self.rx_graph.add_edge(
                rx_indices[edge.src],
                rx_indices[edge.dst],
                edge.to_dict(),
            )

        self.w_eff_csr, _ = self.build_w_eff()
        self.rho_unscaled: float = compute_spectral_radius(self.w_eff_csr)

    def build_w_eff(
        self,
        channels: Collection[CausalChannel] | None = None,
    ) -> tuple[sp.csr_matrix, list[tuple[CausalEdge, float]]]:
        """Build sparse ``W_eff`` with ``W_eff[dst, src]`` convention."""
        active_set = set(ALL_CHANNELS) if channels is None else set(channels)
        n = len(self.nodes)
        rows: list[int] = []
        cols: list[int] = []
        vals: list[float] = []
        active_edges: list[tuple[CausalEdge, float]] = []

        for edge in self.edges:
            if edge.channel not in active_set:
                continue
            src_idx = self.node_to_idx[edge.src]
            dst_idx = self.node_to_idx[edge.dst]
            w_eff = edge.effective_weight
            rows.append(dst_idx)
            cols.append(src_idx)
            vals.append(w_eff)
            active_edges.append((edge, w_eff))

        if not rows:
            return sp.csr_matrix((n, n), dtype=np.float64), active_edges

        mat = sp.csr_matrix(
            (
                np.asarray(vals, dtype=np.float64),
                (np.asarray(rows, dtype=np.int32), np.asarray(cols, dtype=np.int32)),
            ),
            shape=(n, n),
            dtype=np.float64,
        )
        mat.sum_duplicates()
        return mat, active_edges

    def spectral_stats(
        self,
        *,
        channels: Collection[CausalChannel] | None = None,
        gamma: float = DEFAULT_GAMMA,
        max_rho: float = MAX_SPECTRAL_RADIUS,
    ) -> dict[str, Any]:
        """Compute spectral radius and automatic damping-clamp statistics."""
        if gamma < 0.0:
            raise ValueError(f"gamma must be >= 0, got {gamma}")
        if not (0.0 < max_rho < 1.0):
            raise ValueError(f"max_rho must be in (0, 1), got {max_rho}")
        mat, _ = self.build_w_eff(channels)
        rho_raw = compute_spectral_radius(mat)
        clamped = False
        gamma_eff = gamma
        if rho_raw > 0.0 and gamma * rho_raw > max_rho:
            gamma_eff = max_rho / rho_raw
            clamped = True
        rho_eff = gamma_eff * rho_raw
        return {
            "spectral_radius_unscaled": round(rho_raw, 8),
            "gamma_requested": round(gamma, 8),
            "gamma_effective": round(gamma_eff, 8),
            "spectral_radius_effective": round(rho_eff, 8),
            "max_rho_cap": round(max_rho, 4),
            "spectral_clamped": clamped,
        }

    def propagate_vector(
        self,
        initial_shocks: Mapping[str, float],
        *,
        channels: Collection[CausalChannel] | None = None,
        gamma: float = DEFAULT_GAMMA,
        max_rho: float = MAX_SPECTRAL_RADIUS,
        top_k_paths: int = 8,
    ) -> dict[str, Any]:
        """Solve ``delta_x = (I - gamma_eff * W_eff)^(-1) s_0`` for any shock vector."""
        if gamma < 0.0:
            raise ValueError(f"gamma must be >= 0, got {gamma}")
        if not (0.0 < max_rho < 1.0):
            raise ValueError(f"max_rho must be in (0, 1), got {max_rho}")

        active_channels = tuple(
            ch for ch in ALL_CHANNELS if channels is None or ch in channels
        )
        w_eff, active_edges = self.build_w_eff(active_channels)
        n = len(self.nodes)
        rho_raw = compute_spectral_radius(w_eff)

        spectral_clamped = False
        gamma_eff = gamma
        if rho_raw > 0.0 and gamma * rho_raw > max_rho:
            gamma_eff = max_rho / rho_raw
            spectral_clamped = True
            logger.warning(
                "Leontief v5 spectral clamp engaged: rho=%.6f gamma_req=%.4f -> gamma_eff=%.6f",
                rho_raw,
                gamma,
                gamma_eff,
            )
        rho_eff = gamma_eff * rho_raw

        s0 = np.zeros(n, dtype=np.float64)
        clean_shocks: dict[str, float] = {}
        for eid, mag in initial_shocks.items():
            if eid not in self.node_to_idx:
                raise KeyError(f"Unknown source entity_id: {eid}")
            val = float(mag)
            s0[self.node_to_idx[eid]] += val
            clean_shocks[eid] = clean_shocks.get(eid, 0.0) + val

        gamma_w = (gamma_eff * w_eff).tocsr()
        eye = sp.eye(n, format="csc", dtype=np.float64)
        system_mat = (eye - gamma_w.tocsc()).tocsc()
        exact_x = np.asarray(spla.spsolve(system_mat, s0), dtype=np.float64)

        neumann_x, neumann_iters = _solve_neumann_cross_check(gamma_w, s0)
        max_diff = float(np.max(np.abs(exact_x - neumann_x))) if n > 0 else 0.0
        if max_diff >= EXACT_VS_NEUMANN_TOL:
            raise RuntimeError(
                f"Neumann vs exact Leontief solve diverged: max_diff={max_diff:.3e}"
            )

        delta_x = {eid: round(float(exact_x[idx]), 8) for idx, eid in enumerate(self.idx_to_node)}
        etf_delta_x = {sym: delta_x[sym] for sym in ETF_SYMBOLS}
        top_paths = _extract_top_paths(
            active_edges,
            self.node_to_idx,
            clean_shocks,
            gamma_eff,
            top_k=top_k_paths,
        )

        return {
            "initial_shocks": clean_shocks,
            "channels": list(active_channels),
            "delta_x": delta_x,
            "etf_delta_x": etf_delta_x,
            "spectral_radius_unscaled": round(rho_raw, 8),
            "gamma_requested": round(gamma, 8),
            "gamma_effective": round(gamma_eff, 8),
            "spectral_radius_effective": round(rho_eff, 8),
            "spectral_clamped": spectral_clamped,
            "neumann_iterations": neumann_iters,
            "neumann_vs_exact_max_diff": float(f"{max_diff:.3e}"),
            "top_paths": top_paths,
            "graph_hash": self.graph_hash,
        }

    def propagate_shock(
        self,
        source_node: str,
        magnitude: float = 1.0,
        channels: Collection[CausalChannel] | None = None,
        *,
        gamma: float = DEFAULT_GAMMA,
        max_rho: float = MAX_SPECTRAL_RADIUS,
        top_k_paths: int = 8,
    ) -> dict[str, Any]:
        """Propagate a single-node disruption shock through the frozen Leontief graph."""
        result = self.propagate_vector(
            {source_node: magnitude},
            channels=channels,
            gamma=gamma,
            max_rho=max_rho,
            top_k_paths=top_k_paths,
        )
        result["source_node"] = source_node
        result["magnitude"] = float(magnitude)
        return result

    def to_frozen_payload(self) -> dict[str, Any]:
        """Build complete immutable frozen snapshot dictionary for JSON persistence."""
        node_type_counts = dict(sorted(Counter(n.node_type for n in self.nodes).items()))
        channel_counts = dict(sorted(Counter(ed.channel for ed in self.edges).items()))
        scenarios: dict[str, Any] = {}
        for scenario_name, (src_node, mag, desc) in CANONICAL_SCENARIOS.items():
            res = self.propagate_shock(src_node, magnitude=mag)
            res["description"] = desc
            scenarios[scenario_name] = res

        return {
            "schema_version": SCHEMA_VERSION,
            "graph_hash": self.graph_hash,
            "provenance_audit": {
                "frozen_before_returns": True,
                "consulted_historical_returns": False,
                "generic_related_to_edges": 0,
                "sources": [
                    "EIA World Oil Transit Chokepoints",
                    "IMF PortWatch Maritime Chokepoints & Ports",
                    "UNCTAD Review of Maritime Transport",
                    "Public semiconductor foundry/equipment/packaging disclosures",
                    "U.S. DOC BIS Export Administration Regulations (public rules)",
                    "OPEC / IEA public spare-capacity & refining structure",
                ],
                "formula": (
                    "W_eff[dst, src] = signed_weight * (1 + 0.5*(1 - sigma)) / (1 + B_dst); "
                    "delta_x = (I - gamma_eff * W_eff)^(-1) s_0"
                ),
            },
            "summary": {
                "node_count": len(self.nodes),
                "edge_count": len(self.edges),
                "rx_node_count": int(self.rx_graph.num_nodes()),
                "rx_edge_count": int(self.rx_graph.num_edges()),
                "node_type_counts": node_type_counts,
                "channel_counts": channel_counts,
                "etf_count": len(ETF_SYMBOLS),
                "etf_symbols": list(ETF_SYMBOLS),
            },
            "spectral_stats": self.spectral_stats(),
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [ed.to_dict() for ed in self.edges],
            "scenarios": scenarios,
        }

    def save_frozen_snapshot(self, path: Path = FROZEN_SNAPSHOT_PATH) -> Path:
        """Persist frozen graph snapshot JSON deterministically."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_frozen_payload()
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return path


_CACHED_GRAPH: LeontiefV5Graph | None = None


def build_leontief_v5_graph() -> LeontiefV5Graph:
    """Construct a fresh frozen ``LeontiefV5Graph`` instance."""
    nodes = _build_nodes()
    node_by_id = {n.entity_id: n for n in nodes}
    edges = _build_edges(node_by_id)
    return LeontiefV5Graph(nodes=nodes, edges=edges)


def get_leontief_v5_graph() -> LeontiefV5Graph:
    """Return process-cached frozen ``LeontiefV5Graph`` instance."""
    global _CACHED_GRAPH
    if _CACHED_GRAPH is None:
        _CACHED_GRAPH = build_leontief_v5_graph()
    return _CACHED_GRAPH


def propagate_shock(
    source_node: str,
    magnitude: float = 1.0,
    channels: Collection[CausalChannel] | None = None,
) -> dict[str, Any]:
    """Module-level helper propagating a shock through the frozen v5 Leontief graph."""
    return get_leontief_v5_graph().propagate_shock(
        source_node=source_node,
        magnitude=magnitude,
        channels=channels,
    )


def write_frozen_snapshot(path: Path = FROZEN_SNAPSHOT_PATH) -> dict[str, Any]:
    """Build, validate, persist, and return the frozen v5 Leontief snapshot."""
    graph = build_leontief_v5_graph()
    payload = graph.to_frozen_payload()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def run_self_check(output_path: Path = FROZEN_SNAPSHOT_PATH) -> dict[str, Any]:
    """Validate structural invariants, determinism, spectral stability, and scenario signs."""
    g1 = build_leontief_v5_graph()
    g2 = build_leontief_v5_graph()

    assert len(g1.nodes) >= 55, f"Expected >= 55 nodes, got {len(g1.nodes)}"
    assert len(g1.edges) >= 140, f"Expected >= 140 edges, got {len(g1.edges)}"
    assert g1.rx_graph.num_nodes() == len(g1.nodes)
    assert g1.rx_graph.num_edges() == len(g1.edges)
    assert g1.graph_hash == g2.graph_hash, "graph_hash is not deterministic!"

    # Verify all required entities exist
    present = set(g1.node_by_id)
    for required_group in (
        REQUIRED_CHOKEPOINTS_AND_PORTS,
        REQUIRED_BOTTLENECKS,
        REQUIRED_CORPORATES,
        ETF_SYMBOLS,
    ):
        missing = [eid for eid in required_group if eid not in present]
        assert not missing, f"Missing required entities: {missing}"

    # Verify all edges use strictly typed channels (zero RELATED_TO)
    valid_channels = set(ALL_CHANNELS)
    for ed in g1.edges:
        assert ed.channel in valid_channels, f"Invalid channel: {ed.channel}"
        assert 0.0 <= ed.substitutability_sigma <= 1.0
        assert ed.slack_buffer_B == g1.node_by_id[ed.dst].slack_buffer_B

    # Verify spectral stability on full graph AND extreme forced gamma > 0.90/rho
    stats = g1.spectral_stats()
    assert float(stats["spectral_radius_effective"]) <= MAX_SPECTRAL_RADIUS + 1e-12
    forced_clamp = g1.spectral_stats(gamma=5.0)
    assert forced_clamp["spectral_clamped"] is True
    assert float(forced_clamp["spectral_radius_effective"]) <= MAX_SPECTRAL_RADIUS + 1e-12

    # Verify canonical scenario sign economics (structural priors only)
    hormuz = g1.propagate_shock("CHOKE_HORMUZ", 1.0)
    for pos in ("USO", "BNO", "XLE", "ITA", "GLD", "BOAT"):
        val = hormuz["delta_x"][pos]
        assert val > 0.0, f"Expected Hormuz {pos} > 0, got {val}"
    for neg in ("JETS", "CORP_DAL", "CORP_UAL", "SMH", "SPY"):
        val = hormuz["delta_x"][neg]
        assert val < 0.0, f"Expected Hormuz {neg} < 0, got {val}"

    red_sea = g1.propagate_shock("CHOKE_BAB_EL_MANDEB", 1.0)
    for pos in ("BOAT", "BDRY", "CORP_MAERSK", "BNO", "ITA"):
        assert red_sea["delta_x"][pos] > 0.0, f"Expected Red Sea {pos} > 0"
    for neg in ("JETS", "SPY"):
        assert red_sea["delta_x"][neg] < 0.0, f"Expected Red Sea {neg} < 0"

    taiwan = g1.propagate_shock("CHOKE_TAIWAN_STRAIT", 1.0)
    for pos in ("ITA", "GLD", "TLT", "UUP", "BOAT"):
        assert taiwan["delta_x"][pos] > 0.0, f"Expected Taiwan {pos} > 0"
    for neg in ("CORP_TSM", "CORP_NVDA", "SMH", "SOXX", "QQQ", "SPY"):
        assert taiwan["delta_x"][neg] < 0.0, f"Expected Taiwan {neg} < 0"

    bis = g1.propagate_shock("REG_US_BIS", 1.0)
    for neg in ("CORP_ASML", "CORP_NVDA", "SMH", "SOXX"):
        assert bis["delta_x"][neg] < 0.0, f"Expected BIS {neg} < 0"

    black_sea = g1.propagate_shock("CHOKE_BOSPORUS", 1.0)
    for pos in ("BDRY", "BNO", "GLD", "ITA"):
        assert black_sea["delta_x"][pos] > 0.0, f"Expected Black Sea {pos} > 0"

    panama = g1.propagate_shock("CHOKE_PANAMA", 1.0)
    for pos in ("BDRY", "BOAT"):
        assert panama["delta_x"][pos] > 0.0, f"Expected Panama {pos} > 0"

    payload = write_frozen_snapshot(output_path)
    return {
        "output_path": str(output_path),
        "graph_hash": payload["graph_hash"],
        "summary": payload["summary"],
        "spectral_stats": payload["spectral_stats"],
        "forced_clamp_check": forced_clamp,
        "scenario_checks_passed": list(CANONICAL_SCENARIOS.keys()),
    }


__all__ = [
    "ALL_CHANNELS",
    "CANONICAL_SCENARIOS",
    "DEFAULT_GAMMA",
    "ETF_SYMBOLS",
    "FROZEN_SNAPSHOT_PATH",
    "MAX_SPECTRAL_RADIUS",
    "REQUIRED_BOTTLENECKS",
    "REQUIRED_CHOKEPOINTS_AND_PORTS",
    "REQUIRED_CORPORATES",
    "SCHEMA_VERSION",
    "CausalChannel",
    "CausalEdge",
    "EntityNode",
    "LeontiefV5Graph",
    "NodeType",
    "build_leontief_v5_graph",
    "compute_graph_hash",
    "compute_spectral_radius",
    "get_leontief_v5_graph",
    "propagate_shock",
    "run_self_check",
    "write_frozen_snapshot",
]


if __name__ == "__main__":
    summary = run_self_check()
    print(json.dumps(summary, indent=2))
