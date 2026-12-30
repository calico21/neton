"""Frozen Nonlinear State-Dependent Leontief Supply-Chain Graph for Neton v6 TITAN.

Strict invariants:
- ZERO return fitting: constructing ``W_0`` and ``leontief_v6_frozen.json`` NEVER reads
  or imports any historical stock/ETF return files.
- Full provenance: every edge carries a typed causal channel, signed weight in [-1, 1],
  substitutability elasticity sigma in [0, 1], and an explicit economic rationale.
- Sign convention: +1.0 shock at a disruption/chokepoint/port/bottleneck node represents
  a disruption / tightening / cost spike; + impact at an equity/ETF node represents a
  positive price/earnings impact; - represents a negative margin/output impact.
- Spectral stability: ``compute_effective_matrix`` clamps ``gamma_eff`` so that
  ``rho(gamma_eff * W_eff) <= 0.90`` holds for ALL finite ``z_tightness`` and ``alpha``.
- Exact bitemporal ``T_k`` shock auditing: PortWatch shocks are strictly re-anchored to
  ``portwatch_first_tradable_date(event_date)`` (Wednesday after Tuesday release).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import rustworkx as rx
from numpy.typing import NDArray

from pipeline.v6_titan.contracts import (
    V6_DATA_DIR,
    edgar_first_tradable_date,
    portwatch_first_tradable_date,
    portwatch_publication_t_k_utc,
)

NodeType = Literal[
    "maritime_chokepoint",
    "strategic_port",
    "bottleneck",
    "equity",
    "etf",
]

EdgeChannel = Literal[
    "supply_volume",
    "input_cost",
    "freight_rate",
    "revenue_demand",
    "regulatory_access",
    "substitutability",
]

ALLOWED_CHANNELS: frozenset[str] = frozenset(
    {
        "supply_volume",
        "input_cost",
        "freight_rate",
        "revenue_demand",
        "regulatory_access",
        "substitutability",
    }
)

MAX_SPECTRAL_RADIUS_CAP = 0.90
DEFAULT_FROZEN_PATH = V6_DATA_DIR / "leontief_v6_frozen.json"
DEFAULT_SHOCKS_OUT_PATH = V6_DATA_DIR / "leontief_shocks_tk_audited.parquet"
V5_PHYSICAL_SHOCKS_PATH = Path("data/v5_ultra/physical_shocks_2019_2026.parquet")
V5_PORTWATCH_DISRUPTIONS_PATH = Path("data/v5_ultra/portwatch_disruptions.parquet")


@dataclass(frozen=True, slots=True)
class LeontiefV6Node:
    """Single node in the frozen Neton v6 TITAN supply-chain graph."""

    node_id: str
    node_type: NodeType
    cluster: str
    name: str
    region: str = "GLOBAL"


@dataclass(frozen=True, slots=True)
class LeontiefV6Edge:
    """Typed directed edge ``src -> dst`` with signed structural weight."""

    src: str
    dst: str
    channel: EdgeChannel
    signed_weight: float
    substitutability_sigma: float
    rationale: str


@dataclass(frozen=True)
class LeontiefV6Graph:
    """Immutable in-memory representation of the frozen Leontief v6 graph."""

    schema_version: str
    nodes: tuple[LeontiefV6Node, ...]
    edges: tuple[LeontiefV6Edge, ...]
    node_ids: tuple[str, ...]
    node_index: dict[str, int]
    node_types: dict[str, NodeType]
    W_0: NDArray[np.float64]
    w0_sha256: str
    rho_w0: float
    channel_counts: dict[str, int]
    W_lead_lag: NDArray[np.float64]
    equity_mask: NDArray[np.bool_]


def _matrix_sha256(mat: NDArray[np.float64]) -> str:
    """Compute canonical SHA-256 hex digest of a float64 matrix (little-endian C-order)."""
    arr = np.ascontiguousarray(mat, dtype="<f8")
    return hashlib.sha256(arr.tobytes()).hexdigest()


def _spectral_radius(mat: NDArray[np.float64]) -> float:
    """Exact spectral radius ``max(|lambda|)`` for dense square float64 matrix."""
    if mat.size == 0:
        return 0.0
    eigvals = np.linalg.eigvals(mat)
    return float(np.max(np.abs(eigvals)))


def _build_nodes() -> list[LeontiefV6Node]:
    """Construct the canonical 184-node v6 TITAN supply-chain roster."""
    nodes: list[LeontiefV6Node] = []

    def _add(nid: str, ntype: NodeType, cluster: str, name: str, region: str = "GLOBAL") -> None:
        nodes.append(
            LeontiefV6Node(node_id=nid, node_type=ntype, cluster=cluster, name=name, region=region)
        )

    # 1. Maritime Chokepoints (10)
    chokepoints: list[tuple[str, str, str]] = [
        ("CHOKE_HORMUZ", "Strait of Hormuz", "MENA"),
        ("CHOKE_SUEZ", "Suez Canal", "MENA"),
        ("CHOKE_BAB_EL_MANDEB", "Bab el-Mandeb Strait", "MENA"),
        ("CHOKE_MALACCA", "Strait of Malacca", "APAC"),
        ("CHOKE_PANAMA", "Panama Canal", "AMERICAS"),
        ("CHOKE_BOSPORUS", "Bosporus & Turkish Straits", "EMEA"),
        ("CHOKE_GIBRALTAR", "Strait of Gibraltar", "EMEA"),
        ("CHOKE_TAIWAN_STRAIT", "Taiwan Strait", "APAC"),
        ("CHOKE_DANISH_STRAITS", "Danish Straits", "EUROPE"),
        ("CHOKE_CAPE_GOOD_HOPE", "Cape of Good Hope", "AFRICA"),
    ]
    for nid, name, reg in chokepoints:
        _add(nid, "maritime_chokepoint", "chokepoint", name, reg)

    # 2. Strategic Ports / Hubs (6)
    ports: list[tuple[str, str, str]] = [
        ("PORT_ROTTERDAM", "Port of Rotterdam", "EUROPE"),
        ("PORT_SINGAPORE", "Port of Singapore", "APAC"),
        ("PORT_KAOHSIUNG", "Port of Kaohsiung", "APAC"),
        ("PORT_SHANGHAI", "Port of Shanghai", "APAC"),
        ("PORT_FUJAIRAH", "Port of Fujairah", "MENA"),
        ("PORT_HOUSTON", "Port of Houston", "AMERICAS"),
    ]
    for nid, name, reg in ports:
        _add(nid, "strategic_port", "port", name, reg)

    # 3. Commodities / Physical Bottlenecks / Macro Nodes (16)
    bottlenecks: list[tuple[str, str]] = [
        ("BN_CRUDE_BRENT", "Brent Crude Physical Supply Tightness"),
        ("BN_REFINING_CRACK", "Complex Refining Capacity & Crack Spread"),
        ("BN_LNG_GLOBAL", "Global LNG Liquefaction & Spot Supply"),
        ("BN_DRY_BULK_FREIGHT", "Dry Bulk Freight & Capesize/Panamax Rates"),
        ("BN_CONTAINER_FREIGHT", "Global Container Freight Rates & TEU Capacity"),
        ("BN_TANKER_FREIGHT", "Crude & Product Tanker Freight Rates"),
        ("BN_EUV_LITHO", "EUV Lithography Tools & Export Access"),
        ("BN_FOUNDRY_LEADING", "Leading-Edge Semiconductor Foundry & Packaging"),
        ("BN_DRAM_NAND", "DRAM / HBM / NAND Memory Supply"),
        ("BN_FERTILIZER_NITROGEN", "Nitrogen / Potash / Phosphate Fertilizer Supply"),
        ("BN_COPPER_METALS", "Refined Copper & Base Metals Supply"),
        ("BN_STEEL_IRON", "Iron Ore, Met Coal & Steel Supply"),
        ("BN_URANIUM_NUCLEAR", "Uranium Fuel & Enrichment Supply"),
        ("BN_GRID_POWER", "Electric Grid Transformers & Power Capacity"),
        ("BN_US_RATES_USD", "US Real Rates & USD Funding Tightness"),
        ("BN_JET_FUEL", "Global Aviation Jet Fuel Supply & Price"),
    ]
    for nid, name in bottlenecks:
        _add(nid, "bottleneck", "bottleneck", name, "GLOBAL")

    # 4. Core ETFs (20)
    etfs: list[tuple[str, str, str]] = [
        ("USO", "energy_commodity", "United States Oil Fund"),
        ("BNO", "energy_commodity", "United States Brent Oil Fund"),
        ("UNG", "energy_commodity", "United States Natural Gas Fund"),
        ("UGA", "energy_commodity", "United States Gasoline Fund"),
        ("XLE", "energy_equity", "Energy Select Sector SPDR"),
        ("XOP", "energy_equity", "SPDR S&P Oil & Gas E&P ETF"),
        ("OIH", "energy_equity", "VanEck Oil Services ETF"),
        ("ITA", "defense_aero", "iShares U.S. Aerospace & Defense ETF"),
        ("JETS", "airlines", "U.S. Global Jets ETF"),
        ("BDRY", "shipping", "Breakwave Dry Bulk Shipping ETF"),
        ("BOAT", "shipping", "SonicShares Global Shipping ETF"),
        ("SMH", "semis", "VanEck Semiconductor ETF"),
        ("SOXX", "semis", "iShares Semiconductor ETF"),
        ("GLD", "metals_macro", "SPDR Gold Shares"),
        ("SLV", "metals_macro", "iShares Silver Trust"),
        ("TLT", "rates_macro", "iShares 20+ Year Treasury Bond ETF"),
        ("IEF", "rates_macro", "iShares 7-10 Year Treasury Bond ETF"),
        ("UUP", "fx_macro", "Invesco DB US Dollar Index Bullish Fund"),
        ("SPY", "broad_equity", "SPDR S&P 500 ETF Trust"),
        ("QQQ", "broad_equity", "Invesco QQQ Trust"),
    ]
    for sym, cluster, name in etfs:
        _add(sym, "etf", cluster, name, "US")

    # 5. Supply-Chain Equities (132)
    equities: list[tuple[str, str, str, str]] = [
        # --- Tankers / LNG / Dry Bulk / Container Shipping (22) ---
        ("FRO", "tankers_shipping", "Frontline plc", "GLOBAL"),
        ("STNG", "tankers_shipping", "Scorpio Tankers Inc.", "GLOBAL"),
        ("INSW", "tankers_shipping", "International Seaways Inc.", "GLOBAL"),
        ("DHT", "tankers_shipping", "DHT Holdings Inc.", "GLOBAL"),
        ("TNK", "tankers_shipping", "Teekay Tankers Ltd.", "GLOBAL"),
        ("TRMD", "tankers_shipping", "Torm plc", "EUROPE"),
        ("NAT", "tankers_shipping", "Nordic American Tankers Ltd.", "GLOBAL"),
        ("ASC", "tankers_shipping", "Ardmore Shipping Corp.", "GLOBAL"),
        ("LNG", "lng_midstream", "Cheniere Energy Inc.", "US"),
        ("FLNG", "lng_midstream", "FLEX LNG Ltd.", "GLOBAL"),
        ("GLNG", "lng_midstream", "Golar LNG Ltd.", "GLOBAL"),
        ("KMI", "lng_midstream", "Kinder Morgan Inc.", "US"),
        ("WMB", "lng_midstream", "Williams Companies Inc.", "US"),
        ("SBLK", "dry_bulk", "Star Bulk Carriers Corp.", "GLOBAL"),
        ("GOGL", "dry_bulk", "Golden Ocean Group Ltd.", "GLOBAL"),
        ("DSX", "dry_bulk", "Diana Shipping Inc.", "GLOBAL"),
        ("GNK", "dry_bulk", "Genco Shipping & Trading Ltd.", "GLOBAL"),
        ("ZIM", "container_logistics", "ZIM Integrated Shipping Services", "GLOBAL"),
        ("MATX", "container_logistics", "Matson Inc.", "US"),
        ("DAC", "container_logistics", "Danaos Corp.", "GLOBAL"),
        ("CMRE", "container_logistics", "Costamare Inc.", "GLOBAL"),
        ("EXPD", "container_logistics", "Expeditors International", "GLOBAL"),
        # --- Integrated Oil / Refiners / E&P / Oilfield Services (28) ---
        ("XOM", "integrated_oil", "Exxon Mobil Corp.", "US"),
        ("CVX", "integrated_oil", "Chevron Corp.", "US"),
        ("SHEL", "integrated_oil", "Shell plc", "EUROPE"),
        ("TTE", "integrated_oil", "TotalEnergies SE", "EUROPE"),
        ("BP", "integrated_oil", "BP plc", "EUROPE"),
        ("EQNR", "integrated_oil", "Equinor ASA", "EUROPE"),
        ("VLO", "refiners", "Valero Energy Corp.", "US"),
        ("MPC", "refiners", "Marathon Petroleum Corp.", "US"),
        ("PSX", "refiners", "Phillips 66", "US"),
        ("PBF", "refiners", "PBF Energy Inc.", "US"),
        ("DINO", "refiners", "HF Sinclair Corp.", "US"),
        ("COP", "ep", "ConocoPhillips", "US"),
        ("EOG", "ep", "EOG Resources Inc.", "US"),
        ("OXY", "ep", "Occidental Petroleum Corp.", "US"),
        ("DVN", "ep", "Devon Energy Corp.", "US"),
        ("FANG", "ep", "Diamondback Energy Inc.", "US"),
        ("APA", "ep", "APA Corp.", "US"),
        ("CTRA", "ep", "Coterra Energy Inc.", "US"),
        ("EQT", "ep", "EQT Corp.", "US"),
        ("AR", "ep", "Antero Resources Corp.", "US"),
        ("CNQ", "ep", "Canadian Natural Resources Ltd.", "AMERICAS"),
        ("SU", "ep", "Suncor Energy Inc.", "AMERICAS"),
        ("SLB", "ofs", "SLB (Schlumberger)", "GLOBAL"),
        ("HAL", "ofs", "Halliburton Co.", "GLOBAL"),
        ("BKR", "ofs", "Baker Hughes Co.", "GLOBAL"),
        ("NOV", "ofs", "NOV Inc.", "GLOBAL"),
        ("RIG", "ofs", "Transocean Ltd.", "GLOBAL"),
        ("VAL", "ofs", "Valaris Ltd.", "GLOBAL"),
        # --- Semiconductors / Foundry / Equipment / Memory / AI CapEx (30) ---
        ("ASML", "semi_equip", "ASML Holding NV", "EUROPE"),
        ("KLAC", "semi_equip", "KLA Corp.", "US"),
        ("LRCX", "semi_equip", "Lam Research Corp.", "US"),
        ("AMAT", "semi_equip", "Applied Materials Inc.", "US"),
        ("ENTG", "semi_equip", "Entegris Inc.", "US"),
        ("TER", "semi_equip", "Teradyne Inc.", "US"),
        ("TSM", "semi_foundry", "Taiwan Semiconductor Mfg Co.", "APAC"),
        ("INTC", "semi_foundry", "Intel Corp.", "US"),
        ("UMC", "semi_foundry", "United Microelectronics Corp.", "APAC"),
        ("GFS", "semi_foundry", "GlobalFoundries Inc.", "GLOBAL"),
        ("TXN", "semi_foundry", "Texas Instruments Inc.", "US"),
        ("NVDA", "semi_fabless", "NVIDIA Corp.", "US"),
        ("AMD", "semi_fabless", "Advanced Micro Devices Inc.", "US"),
        ("AVGO", "semi_fabless", "Broadcom Inc.", "US"),
        ("QCOM", "semi_fabless", "Qualcomm Inc.", "US"),
        ("MRVL", "semi_fabless", "Marvell Technology Inc.", "US"),
        ("ADI", "semi_fabless", "Analog Devices Inc.", "US"),
        ("NXPI", "semi_fabless", "NXP Semiconductors NV", "EUROPE"),
        ("MCHP", "semi_fabless", "Microchip Technology Inc.", "US"),
        ("ON", "semi_fabless", "ON Semiconductor Corp.", "US"),
        ("MPWR", "semi_fabless", "Monolithic Power Systems Inc.", "US"),
        ("MU", "semi_memory", "Micron Technology Inc.", "US"),
        ("WDC", "semi_memory", "Western Digital Corp.", "US"),
        ("STX", "semi_memory", "Seagate Technology Holdings", "US"),
        ("SNPS", "semi_eda", "Synopsys Inc.", "US"),
        ("CDNS", "semi_eda", "Cadence Design Systems Inc.", "US"),
        ("ANET", "ai_capex", "Arista Networks Inc.", "US"),
        ("VRT", "ai_capex", "Vertiv Holdings Co.", "US"),
        ("SMCI", "ai_capex", "Super Micro Computer Inc.", "US"),
        ("DELL", "ai_capex", "Dell Technologies Inc.", "US"),
        # --- Defense / Aerospace / Airlines / Rail / Freight (26) ---
        ("LMT", "defense", "Lockheed Martin Corp.", "US"),
        ("NOC", "defense", "Northrop Grumman Corp.", "US"),
        ("RTX", "defense", "RTX Corp.", "US"),
        ("GD", "defense", "General Dynamics Corp.", "US"),
        ("LHX", "defense", "L3Harris Technologies Inc.", "US"),
        ("HII", "defense", "Huntington Ingalls Industries", "US"),
        ("LDOS", "defense", "Leidos Holdings Inc.", "US"),
        ("KTOS", "defense", "Kratos Defense & Security", "US"),
        ("BA", "aerospace", "Boeing Co.", "US"),
        ("GE", "aerospace", "GE Aerospace", "US"),
        ("TDG", "aerospace", "TransDigm Group Inc.", "US"),
        ("HWM", "aerospace", "Howmet Aerospace Inc.", "US"),
        ("DAL", "airlines", "Delta Air Lines Inc.", "US"),
        ("UAL", "airlines", "United Airlines Holdings Inc.", "US"),
        ("AAL", "airlines", "American Airlines Group Inc.", "US"),
        ("LUV", "airlines", "Southwest Airlines Co.", "US"),
        ("ALK", "airlines", "Alaska Air Group Inc.", "US"),
        ("JBLU", "airlines", "JetBlue Airways Corp.", "US"),
        ("UNP", "rail_freight", "Union Pacific Corp.", "US"),
        ("NSC", "rail_freight", "Norfolk Southern Corp.", "US"),
        ("CSX", "rail_freight", "CSX Corp.", "US"),
        ("CP", "rail_freight", "Canadian Pacific Kansas City", "AMERICAS"),
        ("CNI", "rail_freight", "Canadian National Railway", "AMERICAS"),
        ("FDX", "rail_freight", "FedEx Corp.", "US"),
        ("UPS", "rail_freight", "United Parcel Service Inc.", "US"),
        ("JBHT", "rail_freight", "J.B. Hunt Transport Services", "US"),
        # --- Fertilizers / Ag / Metals / Uranium / Grid & Heavy Industrials (26) ---
        ("NTR", "fertilizer_ag", "Nutrien Ltd.", "AMERICAS"),
        ("MOS", "fertilizer_ag", "Mosaic Co.", "US"),
        ("CF", "fertilizer_ag", "CF Industries Holdings Inc.", "US"),
        ("ADM", "fertilizer_ag", "Archer-Daniels-Midland Co.", "US"),
        ("BG", "fertilizer_ag", "Bunge Global SA", "GLOBAL"),
        ("DE", "fertilizer_ag", "Deere & Co.", "US"),
        ("FCX", "metals_mining", "Freeport-McMoRan Inc.", "GLOBAL"),
        ("SCCO", "metals_mining", "Southern Copper Corp.", "AMERICAS"),
        ("RIO", "metals_mining", "Rio Tinto plc", "GLOBAL"),
        ("BHP", "metals_mining", "BHP Group Ltd.", "GLOBAL"),
        ("VALE", "metals_mining", "Vale SA", "AMERICAS"),
        ("TECK", "metals_mining", "Teck Resources Ltd.", "AMERICAS"),
        ("NUE", "metals_mining", "Nucor Corp.", "US"),
        ("STLD", "metals_mining", "Steel Dynamics Inc.", "US"),
        ("CLF", "metals_mining", "Cleveland-Cliffs Inc.", "US"),
        ("NEM", "metals_mining", "Newmont Corp.", "GLOBAL"),
        ("CCJ", "uranium_nuclear", "Cameco Corp.", "AMERICAS"),
        ("UEC", "uranium_nuclear", "Uranium Energy Corp.", "US"),
        ("NXE", "uranium_nuclear", "NexGen Energy Ltd.", "AMERICAS"),
        ("BWXT", "uranium_nuclear", "BWX Technologies Inc.", "US"),
        ("ETN", "grid_industrial", "Eaton Corp. plc", "GLOBAL"),
        ("HUBB", "grid_industrial", "Hubbell Inc.", "US"),
        ("PWR", "grid_industrial", "Quanta Services Inc.", "US"),
        ("CAT", "grid_industrial", "Caterpillar Inc.", "GLOBAL"),
        ("NEE", "grid_industrial", "NextEra Energy Inc.", "US"),
        ("CEG", "grid_industrial", "Constellation Energy Corp.", "US"),
    ]
    for sym, cluster, name, reg in equities:
        _add(sym, "equity", cluster, name, reg)

    return nodes


def _build_edges(valid_nodes: set[str]) -> list[LeontiefV6Edge]:
    """Build ~700+ typed directed supply-chain edges using zero return data."""
    edges: list[LeontiefV6Edge] = []
    seen_pairs: set[tuple[str, str]] = set()

    def e(
        src: str,
        dst: str,
        channel: EdgeChannel,
        w: float,
        sigma: float,
        rationale: str,
    ) -> None:
        if src not in valid_nodes:
            raise ValueError(f"Unknown edge src node: {src}")
        if dst not in valid_nodes:
            raise ValueError(f"Unknown edge dst node: {dst}")
        if src == dst:
            raise ValueError(f"Self-loop not allowed: {src}")
        if channel not in ALLOWED_CHANNELS:
            raise ValueError(f"Invalid channel {channel!r} on {src}->{dst}")
        if not (-1.0 <= w <= 1.0) or w == 0.0:
            raise ValueError(f"Invalid weight {w} on {src}->{dst}")
        if not (0.0 <= sigma <= 1.0):
            raise ValueError(f"Invalid sigma {sigma} on {src}->{dst}")
        key = (src, dst)
        if key in seen_pairs:
            raise ValueError(f"Duplicate edge {src}->{dst}")
        seen_pairs.add(key)
        edges.append(
            LeontiefV6Edge(
                src=src,
                dst=dst,
                channel=channel,
                signed_weight=round(float(w), 4),
                substitutability_sigma=round(float(sigma), 4),
                rationale=rationale,
            )
        )

    # =========================================================================
    # A. CHOKEPOINT -> CHOKEPOINT / PORT / BOTTLENECK (49 edges)
    # =========================================================================
    # Hormuz (~20% global petroleum liquids, ~20% global LNG)
    e(
        "CHOKE_HORMUZ",
        "BN_CRUDE_BRENT",
        "supply_volume",
        0.45,
        0.15,
        "EIA: ~20% global seaborne petroleum liquids transit Hormuz",
    )
    e(
        "CHOKE_HORMUZ",
        "BN_LNG_GLOBAL",
        "supply_volume",
        0.42,
        0.18,
        "EIA: Qatar/UAE LNG exports transit Hormuz",
    )
    e(
        "CHOKE_HORMUZ",
        "BN_TANKER_FREIGHT",
        "freight_rate",
        0.38,
        0.25,
        "Hormuz closure spikes VLCC/product war-risk and ton-miles",
    )
    e(
        "CHOKE_HORMUZ",
        "BN_REFINING_CRACK",
        "input_cost",
        0.25,
        0.28,
        "Middle East distillate/naphtha disruption tightens global cracks",
    )
    e(
        "CHOKE_HORMUZ",
        "BN_FERTILIZER_NITROGEN",
        "supply_volume",
        0.22,
        0.30,
        "Persian Gulf urea/ammonia exports transit Hormuz",
    )
    e(
        "CHOKE_HORMUZ",
        "PORT_FUJAIRAH",
        "supply_volume",
        0.35,
        0.22,
        "Fujairah bunkering/storage hub absorbs Hormuz bypass flows",
    )
    e(
        "CHOKE_HORMUZ",
        "BN_US_RATES_USD",
        "revenue_demand",
        0.15,
        0.50,
        "Severe oil shock boosts inflation premia and safe-haven USD",
    )

    # Suez Canal (~12% global trade, Red Sea-Med corridor)
    e(
        "CHOKE_SUEZ",
        "CHOKE_CAPE_GOOD_HOPE",
        "substitutability",
        0.48,
        0.65,
        "Suez disruption reroutes East-West traffic around Cape",
    )
    e(
        "CHOKE_SUEZ",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.34,
        0.35,
        "Suez closure adds 10-14 transit days lifting TEU rates",
    )
    e(
        "CHOKE_SUEZ",
        "BN_TANKER_FREIGHT",
        "freight_rate",
        0.28,
        0.40,
        "Product/crude tankers lengthen Europe-Asia voyages",
    )
    e(
        "CHOKE_SUEZ",
        "BN_DRY_BULK_FREIGHT",
        "freight_rate",
        0.18,
        0.45,
        "Grain/fertilizer bulk rerouting increases ton-mile demand",
    )
    e(
        "CHOKE_SUEZ",
        "BN_LNG_GLOBAL",
        "supply_volume",
        0.20,
        0.40,
        "East-West LNG arbitrage corridor restricted",
    )
    e(
        "CHOKE_SUEZ",
        "PORT_ROTTERDAM",
        "supply_volume",
        0.25,
        0.35,
        "Delays Asia-Europe container and product arrivals at Rotterdam",
    )

    # Bab el-Mandeb (Red Sea southern gate)
    e(
        "CHOKE_BAB_EL_MANDEB",
        "CHOKE_SUEZ",
        "supply_volume",
        0.50,
        0.15,
        "Red Sea southern entrance feeds Suez transit volume",
    )
    e(
        "CHOKE_BAB_EL_MANDEB",
        "CHOKE_CAPE_GOOD_HOPE",
        "substitutability",
        0.42,
        0.65,
        "Houthi/Bab el-Mandeb threat diverts fleets to Cape route",
    )
    e(
        "CHOKE_BAB_EL_MANDEB",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.36,
        0.30,
        "Red Sea rerouting removes effective global container capacity",
    )
    e(
        "CHOKE_BAB_EL_MANDEB",
        "BN_TANKER_FREIGHT",
        "freight_rate",
        0.26,
        0.35,
        "Red Sea war-risk spikes refined product tanker rates",
    )
    e(
        "CHOKE_BAB_EL_MANDEB",
        "BN_CRUDE_BRENT",
        "supply_volume",
        0.18,
        0.40,
        "Adds freight friction and delay to Gulf-to-Europe crude",
    )
    e(
        "CHOKE_BAB_EL_MANDEB",
        "BN_LNG_GLOBAL",
        "supply_volume",
        0.18,
        0.40,
        "Restricts Qatar-to-Europe LNG corridor",
    )

    # Cape of Good Hope (rerouting pressure valve)
    e(
        "CHOKE_CAPE_GOOD_HOPE",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.24,
        0.40,
        "Congestion/weather around Cape amplifies voyage duration",
    )
    e(
        "CHOKE_CAPE_GOOD_HOPE",
        "BN_TANKER_FREIGHT",
        "freight_rate",
        0.22,
        0.40,
        "Extended Africa rounding tightens tanker utilization",
    )
    e(
        "CHOKE_CAPE_GOOD_HOPE",
        "BN_DRY_BULK_FREIGHT",
        "freight_rate",
        0.16,
        0.45,
        "Atlantic-Pacific dry bulk Cape corridor tightness",
    )

    # Malacca Strait (Asia energy & trade artery)
    e(
        "CHOKE_MALACCA",
        "PORT_SINGAPORE",
        "supply_volume",
        0.50,
        0.15,
        "Singapore transshipment/bunkering sits at Malacca throat",
    )
    e(
        "CHOKE_MALACCA",
        "BN_CRUDE_BRENT",
        "supply_volume",
        0.28,
        0.30,
        "East Asia crude imports transit Malacca",
    )
    e(
        "CHOKE_MALACCA",
        "BN_LNG_GLOBAL",
        "supply_volume",
        0.26,
        0.32,
        "Middle East/Atlantic LNG cargoes to NE Asia use Malacca",
    )
    e(
        "CHOKE_MALACCA",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.30,
        0.32,
        "Asia-Europe/India boxship congestion amplifies spot TEU",
    )
    e(
        "CHOKE_MALACCA",
        "BN_TANKER_FREIGHT",
        "freight_rate",
        0.26,
        0.32,
        "Rerouting via Lombok/Sunda extends tanker ton-miles",
    )
    e(
        "CHOKE_MALACCA",
        "BN_REFINING_CRACK",
        "input_cost",
        0.22,
        0.30,
        "Disrupts Singapore/Asia middle distillate hub balance",
    )
    e(
        "CHOKE_MALACCA",
        "PORT_SHANGHAI",
        "supply_volume",
        0.22,
        0.35,
        "Delays upstream raw/box feeds bound for Shanghai",
    )

    # Panama Canal (US Gulf-Asia LNG, grain, containers)
    e(
        "CHOKE_PANAMA",
        "BN_LNG_GLOBAL",
        "supply_volume",
        0.25,
        0.42,
        "Draft limits force US Gulf LNG around Cape/Suez",
    )
    e(
        "CHOKE_PANAMA",
        "BN_DRY_BULK_FREIGHT",
        "freight_rate",
        0.28,
        0.38,
        "US Gulf grain exports to Asia absorb Panamax ton-miles",
    )
    e(
        "CHOKE_PANAMA",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.24,
        0.40,
        "Asia-US East Coast boxes divert or queue",
    )
    e(
        "CHOKE_PANAMA",
        "BN_FERTILIZER_NITROGEN",
        "supply_volume",
        0.14,
        0.45,
        "Slows Gulf/Andean fertilizer & ag logistics",
    )
    e(
        "CHOKE_PANAMA",
        "PORT_HOUSTON",
        "supply_volume",
        0.22,
        0.38,
        "Backlogs US Gulf petrochemical/LNG/refined exports",
    )

    # Bosporus & Turkish Straits (Black Sea grain, crude, fertilizer)
    e(
        "CHOKE_BOSPORUS",
        "BN_DRY_BULK_FREIGHT",
        "freight_rate",
        0.26,
        0.35,
        "Black Sea wheat/corn export disruption adds haul length",
    )
    e(
        "CHOKE_BOSPORUS",
        "BN_FERTILIZER_NITROGEN",
        "supply_volume",
        0.28,
        0.30,
        "Black Sea urea/ammonia/potash corridor constrained",
    )
    e(
        "CHOKE_BOSPORUS",
        "BN_CRUDE_BRENT",
        "supply_volume",
        0.24,
        0.38,
        "CPC/Russian Black Sea crude transit constraint",
    )
    e(
        "CHOKE_BOSPORUS",
        "BN_TANKER_FREIGHT",
        "freight_rate",
        0.24,
        0.38,
        "Suezmax/Aframax delays lift regional crude freight",
    )
    e(
        "CHOKE_BOSPORUS",
        "BN_STEEL_IRON",
        "supply_volume",
        0.14,
        0.45,
        "Black Sea steel/semifinished export bottleneck",
    )

    # Gibraltar (Med-Atlantic corridor)
    e(
        "CHOKE_GIBRALTAR",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.18,
        0.45,
        "Med-Atlantic transshipment gateway friction",
    )
    e(
        "CHOKE_GIBRALTAR",
        "BN_LNG_GLOBAL",
        "supply_volume",
        0.14,
        0.48,
        "US/Atlantic LNG entering Mediterranean Europe",
    )
    e(
        "CHOKE_GIBRALTAR",
        "PORT_ROTTERDAM",
        "supply_volume",
        0.16,
        0.48,
        "Med-North Europe feeder disruption",
    )

    # Taiwan Strait (global leading-edge foundry & East Asia shipping)
    e(
        "CHOKE_TAIWAN_STRAIT",
        "BN_FOUNDRY_LEADING",
        "supply_volume",
        0.55,
        0.08,
        "Majority of sub-7nm global foundry capacity on Taiwan",
    )
    e(
        "CHOKE_TAIWAN_STRAIT",
        "BN_DRAM_NAND",
        "supply_volume",
        0.24,
        0.32,
        "East Asia memory fabs/packaging supply chain risk",
    )
    e(
        "CHOKE_TAIWAN_STRAIT",
        "PORT_KAOHSIUNG",
        "supply_volume",
        0.52,
        0.12,
        "Kaohsiung is Taiwan's primary deepwater semiconductor/box port",
    )
    e(
        "CHOKE_TAIWAN_STRAIT",
        "PORT_SHANGHAI",
        "supply_volume",
        0.30,
        0.30,
        "South-North China coastal shipping disrupted",
    )
    e(
        "CHOKE_TAIWAN_STRAIT",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.32,
        0.28,
        "Major global liner lane war-risk/rerouting",
    )
    e(
        "CHOKE_TAIWAN_STRAIT",
        "BN_US_RATES_USD",
        "revenue_demand",
        0.18,
        0.45,
        "Global risk-off shock triggers USD funding demand",
    )

    # Danish Straits (Baltic energy, fertilizers, metals)
    e(
        "CHOKE_DANISH_STRAITS",
        "BN_CRUDE_BRENT",
        "supply_volume",
        0.18,
        0.42,
        "Baltic crude export corridor tightening",
    )
    e(
        "CHOKE_DANISH_STRAITS",
        "BN_FERTILIZER_NITROGEN",
        "supply_volume",
        0.18,
        0.42,
        "Baltic potash/nitrogen export friction",
    )
    e(
        "CHOKE_DANISH_STRAITS",
        "BN_TANKER_FREIGHT",
        "freight_rate",
        0.16,
        0.45,
        "Aframax shadow-fleet / ice-class delays",
    )
    e(
        "CHOKE_DANISH_STRAITS",
        "PORT_ROTTERDAM",
        "supply_volume",
        0.14,
        0.48,
        "Baltic-North Sea feeder cargo disruption",
    )

    # =========================================================================
    # B. STRATEGIC PORTS -> BOTTLENECKS (19 edges)
    # =========================================================================
    e(
        "PORT_ROTTERDAM",
        "BN_REFINING_CRACK",
        "input_cost",
        0.24,
        0.32,
        "ARA Europe refining/storage hub outage tightens distillates",
    )
    e(
        "PORT_ROTTERDAM",
        "BN_LNG_GLOBAL",
        "supply_volume",
        0.18,
        0.38,
        "Gate terminal is key NW Europe LNG regas entry",
    )
    e(
        "PORT_ROTTERDAM",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.20,
        0.38,
        "Europe's largest container port congestion backs up boxes",
    )
    e(
        "PORT_SINGAPORE",
        "BN_REFINING_CRACK",
        "input_cost",
        0.26,
        0.28,
        "Global bunkering/refining pricing benchmark hub",
    )
    e(
        "PORT_SINGAPORE",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.28,
        0.28,
        "World's largest transshipment port delays cascade globally",
    )
    e(
        "PORT_SINGAPORE",
        "BN_TANKER_FREIGHT",
        "freight_rate",
        0.20,
        0.35,
        "Floating storage and bunker queues tighten tanker fleet",
    )
    e(
        "PORT_KAOHSIUNG",
        "BN_FOUNDRY_LEADING",
        "supply_volume",
        0.26,
        0.20,
        "Primary export hub for Taiwanese foundry chemicals/wafers",
    )
    e(
        "PORT_KAOHSIUNG",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.18,
        0.35,
        "Trans-Pacific electronics liner port disruption",
    )
    e(
        "PORT_SHANGHAI",
        "BN_CONTAINER_FREIGHT",
        "freight_rate",
        0.34,
        0.25,
        "World's busiest container port drives global TEU tightness",
    )
    e(
        "PORT_SHANGHAI",
        "BN_STEEL_IRON",
        "supply_volume",
        0.20,
        0.35,
        "Yangtze industrial steel/iron ore import hub",
    )
    e(
        "PORT_SHANGHAI",
        "BN_COPPER_METALS",
        "supply_volume",
        0.18,
        0.38,
        "Key Chinese copper cathode & industrial metal gateway",
    )
    e(
        "PORT_SHANGHAI",
        "BN_DRY_BULK_FREIGHT",
        "freight_rate",
        0.20,
        0.35,
        "Port queuing absorbs Capesize/Panamax fleet supply",
    )
    e(
        "PORT_FUJAIRAH",
        "BN_CRUDE_BRENT",
        "supply_volume",
        0.22,
        0.32,
        "Major non-Hormuz Gulf export/storage hub outage",
    )
    e(
        "PORT_FUJAIRAH",
        "BN_TANKER_FREIGHT",
        "freight_rate",
        0.18,
        0.38,
        "Bunkering disruption disrupts Gulf tanker turnarounds",
    )
    e(
        "PORT_HOUSTON",
        "BN_REFINING_CRACK",
        "input_cost",
        0.30,
        0.25,
        "US Gulf Coast refining cluster represents ~50% US capacity",
    )
    e(
        "PORT_HOUSTON",
        "BN_LNG_GLOBAL",
        "supply_volume",
        0.24,
        0.32,
        "Sabine/Gulf Coast LNG export corridor friction",
    )
    e(
        "PORT_HOUSTON",
        "BN_JET_FUEL",
        "input_cost",
        0.22,
        0.32,
        "USGC jet fuel production/Colonial pipeline feed disruption",
    )
    e(
        "PORT_HOUSTON",
        "BN_FERTILIZER_NITROGEN",
        "supply_volume",
        0.16,
        0.40,
        "USGC ammonia/urea petrochemical export hub",
    )
    e(
        "PORT_HOUSTON",
        "BN_DRY_BULK_FREIGHT",
        "freight_rate",
        0.16,
        0.42,
        "US Gulf grain export terminal backlog",
    )

    # =========================================================================
    # C. BOTTLENECK -> BOTTLENECK MULTI-HOP CHAINS (22 edges)
    # =========================================================================
    e(
        "BN_CRUDE_BRENT",
        "BN_REFINING_CRACK",
        "input_cost",
        0.32,
        0.25,
        "Heavy/sour crude scarcity elevates refinery crack volatility",
    )
    e(
        "BN_CRUDE_BRENT",
        "BN_JET_FUEL",
        "input_cost",
        0.48,
        0.18,
        "Crude price spike directly passes into aviation jet fuel",
    )
    e(
        "BN_CRUDE_BRENT",
        "BN_TANKER_FREIGHT",
        "freight_rate",
        0.22,
        0.35,
        "Crude dislocation increases arbitrage voyage lengths",
    )
    e(
        "BN_REFINING_CRACK",
        "BN_JET_FUEL",
        "input_cost",
        0.42,
        0.20,
        "Tight middle-distillate refining spikes jet fuel crack",
    )
    e(
        "BN_LNG_GLOBAL",
        "BN_FERTILIZER_NITROGEN",
        "input_cost",
        0.38,
        0.25,
        "Natural gas/LNG is dominant feedstock for Haber-Bosch ammonia",
    )
    e(
        "BN_LNG_GLOBAL",
        "BN_GRID_POWER",
        "input_cost",
        0.30,
        0.32,
        "Gas price spikes lift marginal power clearing prices",
    )
    e(
        "BN_EUV_LITHO",
        "BN_FOUNDRY_LEADING",
        "supply_volume",
        0.36,
        0.08,
        "EUV tool/service restrictions cap leading-edge wafer ramps",
    )
    e(
        "BN_EUV_LITHO",
        "BN_DRAM_NAND",
        "supply_volume",
        0.20,
        0.28,
        "Advanced DRAM nodes require EUV lithography layers",
    )
    e(
        "BN_FOUNDRY_LEADING",
        "BN_DRAM_NAND",
        "substitutability",
        0.18,
        0.35,
        "CoWoS/HBM packaging links foundry and memory bottlenecks",
    )
    e(
        "BN_COPPER_METALS",
        "BN_GRID_POWER",
        "input_cost",
        0.28,
        0.30,
        "Copper scarcity constrains grid cable and transformer builds",
    )
    e(
        "BN_STEEL_IRON",
        "BN_GRID_POWER",
        "input_cost",
        0.20,
        0.35,
        "Electrical steel/tower costs drive grid expansion costs",
    )
    e(
        "BN_URANIUM_NUCLEAR",
        "BN_GRID_POWER",
        "supply_volume",
        0.22,
        0.38,
        "Nuclear fuel tightness impacts baseload power reliability",
    )
    e(
        "BN_DRY_BULK_FREIGHT",
        "BN_FERTILIZER_NITROGEN",
        "freight_rate",
        0.16,
        0.42,
        "Higher bulk freight lifts delivered fertilizer prices",
    )
    e(
        "BN_DRY_BULK_FREIGHT",
        "BN_STEEL_IRON",
        "freight_rate",
        0.18,
        0.40,
        "Higher Capesize rates lift landed iron ore/met coal costs",
    )
    e(
        "BN_CONTAINER_FREIGHT",
        "BN_US_RATES_USD",
        "revenue_demand",
        0.10,
        0.55,
        "Supply-chain freight inflation nudges yields higher",
    )
    e(
        "BN_CRUDE_BRENT",
        "BN_US_RATES_USD",
        "revenue_demand",
        0.16,
        0.45,
        "Energy price shocks raise inflation expectations & rates",
    )
    e(
        "BN_GRID_POWER",
        "BN_FOUNDRY_LEADING",
        "input_cost",
        0.18,
        0.38,
        "Semiconductor fabs are intensely power-constrained",
    )
    e(
        "BN_GRID_POWER",
        "BN_STEEL_IRON",
        "input_cost",
        0.16,
        0.42,
        "Electric arc furnaces exposed to industrial power spikes",
    )
    e(
        "BN_US_RATES_USD",
        "BN_COPPER_METALS",
        "revenue_demand",
        -0.20,
        0.45,
        "Stronger USD & higher real rates weigh on dollar-priced metals",
    )
    e(
        "BN_US_RATES_USD",
        "BN_STEEL_IRON",
        "revenue_demand",
        -0.15,
        0.48,
        "Higher financing costs slow construction/steel demand",
    )

    # =========================================================================
    # D. BOTTLENECK -> CORE ETFs (36 edges)
    # =========================================================================
    e(
        "BN_CRUDE_BRENT",
        "USO",
        "supply_volume",
        0.55,
        0.10,
        "WTI crude ETF tracks global oil tightness",
    )
    e(
        "BN_CRUDE_BRENT",
        "BNO",
        "supply_volume",
        0.62,
        0.08,
        "Brent crude ETF directly tracks seaborne oil shocks",
    )
    e(
        "BN_CRUDE_BRENT",
        "UGA",
        "input_cost",
        0.42,
        0.18,
        "Higher crude drives retail gasoline futures",
    )
    e(
        "BN_REFINING_CRACK",
        "UGA",
        "supply_volume",
        0.46,
        0.15,
        "Refining tightness directly spikes RBOB gasoline ETF",
    )
    e(
        "BN_LNG_GLOBAL",
        "UNG",
        "supply_volume",
        0.45,
        0.25,
        "Global LNG pull tightens Henry Hub natural gas balance",
    )
    e(
        "BN_DRY_BULK_FREIGHT",
        "BDRY",
        "freight_rate",
        0.65,
        0.08,
        "BDRY directly tracks Capesize/Panamax/Supramax FFA rates",
    )
    e(
        "BN_CONTAINER_FREIGHT",
        "BOAT",
        "freight_rate",
        0.48,
        0.15,
        "BOAT heavily weights global container/shipping equities",
    )
    e(
        "BN_TANKER_FREIGHT",
        "BOAT",
        "freight_rate",
        0.36,
        0.22,
        "Tanker earnings lift global shipping ETF",
    )
    e(
        "BN_JET_FUEL",
        "JETS",
        "input_cost",
        -0.40,
        0.22,
        "Jet fuel is #1 variable cost squeezing airline ETF",
    )
    e(
        "BN_FOUNDRY_LEADING",
        "SMH",
        "supply_volume",
        -0.30,
        0.20,
        "Leading-edge wafer halt impairs fabless/foundry earnings",
    )
    e(
        "BN_FOUNDRY_LEADING",
        "SOXX",
        "supply_volume",
        -0.28,
        0.22,
        "Broad semiconductor supply disruption hits SOXX",
    )
    e(
        "BN_EUV_LITHO",
        "SMH",
        "regulatory_access",
        -0.26,
        0.18,
        "Lithography export bans cut equipment & China AI sales",
    )
    e(
        "BN_EUV_LITHO",
        "SOXX",
        "regulatory_access",
        -0.24,
        0.20,
        "BIS controls compress global semi addressable market",
    )
    e(
        "BN_US_RATES_USD",
        "TLT",
        "revenue_demand",
        -0.60,
        0.10,
        "Rising US yields mechanically depress long-duration Treasuries",
    )
    e(
        "BN_US_RATES_USD",
        "IEF",
        "revenue_demand",
        -0.48,
        0.10,
        "Rising yields lower 7-10Y Treasury prices",
    )
    e(
        "BN_US_RATES_USD",
        "UUP",
        "revenue_demand",
        0.58,
        0.10,
        "Higher US rates and funding stress strengthen USD index",
    )
    e(
        "BN_US_RATES_USD",
        "GLD",
        "revenue_demand",
        -0.22,
        0.35,
        "Higher real yields create opportunity cost for gold",
    )
    e(
        "BN_US_RATES_USD",
        "SLV",
        "revenue_demand",
        -0.24,
        0.35,
        "Stronger USD & rates weigh on silver",
    )
    e(
        "BN_US_RATES_USD",
        "QQQ",
        "revenue_demand",
        -0.28,
        0.30,
        "Long-duration tech multiples sensitive to real discount rates",
    )
    e(
        "BN_US_RATES_USD",
        "SPY",
        "revenue_demand",
        -0.18,
        0.35,
        "Tighter financial conditions weigh on broad equities",
    )
    e(
        "BN_CRUDE_BRENT",
        "GLD",
        "revenue_demand",
        0.18,
        0.40,
        "Geopolitical energy shocks lift gold safe-haven demand",
    )
    e(
        "BN_CRUDE_BRENT",
        "SPY",
        "input_cost",
        -0.16,
        0.38,
        "Energy supply shock acts as broad corporate/consumer tax",
    )
    e(
        "BN_CRUDE_BRENT",
        "ITA",
        "revenue_demand",
        0.16,
        0.42,
        "Kinetic MENA/oil shocks reinforce defense spending sentiment",
    )
    e(
        "BN_COPPER_METALS",
        "SLV",
        "substitutability",
        0.22,
        0.40,
        "Industrial metals co-move with silver demand",
    )
    e(
        "BN_FERTILIZER_NITROGEN",
        "SPY",
        "input_cost",
        -0.06,
        0.55,
        "Food/ag inflation mildly pressures broad margins",
    )
    e(
        "BN_CONTAINER_FREIGHT",
        "SPY",
        "input_cost",
        -0.08,
        0.50,
        "Goods freight spikes squeeze importer margins",
    )
    e(
        "CHOKE_TAIWAN_STRAIT",
        "ITA",
        "revenue_demand",
        0.32,
        0.30,
        "Taiwan escalation drives defense procurement expectations",
    )
    e(
        "CHOKE_TAIWAN_STRAIT",
        "GLD",
        "revenue_demand",
        0.28,
        0.30,
        "Major geopolitical flashpoint bids safe-haven gold",
    )
    e(
        "CHOKE_HORMUZ",
        "ITA",
        "revenue_demand",
        0.24,
        0.35,
        "Middle East escalation lifts defense primes",
    )
    e(
        "CHOKE_HORMUZ",
        "GLD",
        "revenue_demand",
        0.22,
        0.35,
        "Hormuz crisis drives safe-haven gold inflow",
    )
    e(
        "CHOKE_BOSPORUS",
        "ITA",
        "revenue_demand",
        0.22,
        0.35,
        "Black Sea war intensity sustains defense backlog",
    )
    e("CHOKE_BOSPORUS", "GLD", "revenue_demand", 0.16, 0.40, "European security shock lifts gold")
    e(
        "CHOKE_BAB_EL_MANDEB",
        "ITA",
        "revenue_demand",
        0.16,
        0.40,
        "Naval air-defense expenditure lifts defense primes",
    )

    # =========================================================================
    # E. BOTTLENECK -> SUPPLY-CHAIN EQUITIES (~215 edges)
    # =========================================================================
    # Tankers (positive freight_rate)
    for sym, w in [
        ("FRO", 0.48),
        ("DHT", 0.46),
        ("INSW", 0.42),
        ("TNK", 0.42),
        ("NAT", 0.44),
        ("STNG", 0.45),
        ("TRMD", 0.43),
        ("ASC", 0.40),
    ]:
        e(
            "BN_TANKER_FREIGHT",
            sym,
            "freight_rate",
            w,
            0.18,
            f"{sym} spot charter earnings leverage tanker freight rates",
        )
    for sym, w in [("STNG", 0.26), ("TRMD", 0.24), ("ASC", 0.22)]:
        e(
            "BN_REFINING_CRACK",
            sym,
            "revenue_demand",
            w,
            0.28,
            f"{sym} product tanker trade flows rise on refining dislocations",
        )

    # LNG & Midstream
    for sym, w in [("LNG", 0.45), ("FLNG", 0.42), ("GLNG", 0.38)]:
        e(
            "BN_LNG_GLOBAL",
            sym,
            "revenue_demand",
            w,
            0.20,
            f"{sym} liquefaction/carrier margins rise on global LNG tightness",
        )
    for sym, w in [("KMI", 0.22), ("WMB", 0.24)]:
        e(
            "BN_LNG_GLOBAL",
            sym,
            "revenue_demand",
            w,
            0.32,
            f"{sym} gas pipeline throughput tracks US LNG feedgas demand",
        )

    # Dry Bulk
    for sym, w in [("SBLK", 0.48), ("GOGL", 0.48), ("DSX", 0.42), ("GNK", 0.44)]:
        e(
            "BN_DRY_BULK_FREIGHT",
            sym,
            "freight_rate",
            w,
            0.18,
            f"{sym} TCE rates directly track dry bulk freight indices",
        )

    # Container & Logistics
    for sym, w in [("ZIM", 0.50), ("MATX", 0.38), ("DAC", 0.36), ("CMRE", 0.34)]:
        e(
            "BN_CONTAINER_FREIGHT",
            sym,
            "freight_rate",
            w,
            0.20,
            f"{sym} spot/charter book benefits from TEU rate spikes",
        )
    e(
        "BN_CONTAINER_FREIGHT",
        "EXPD",
        "freight_rate",
        0.22,
        0.35,
        "Freight forwarder gross yield expands on capacity tightness",
    )
    e(
        "BN_JET_FUEL",
        "EXPD",
        "input_cost",
        -0.14,
        0.42,
        "Airfreight cost spikes slightly compress forwarding spreads",
    )

    # Integrated Oil (Brent + Refining + LNG exposure)
    for sym, w in [
        ("XOM", 0.36),
        ("CVX", 0.36),
        ("SHEL", 0.38),
        ("TTE", 0.35),
        ("BP", 0.36),
        ("EQNR", 0.40),
    ]:
        e(
            "BN_CRUDE_BRENT",
            sym,
            "revenue_demand",
            w,
            0.22,
            f"{sym} upstream realization benefits from Brent tightening",
        )
    for sym, w in [("XOM", 0.18), ("CVX", 0.14), ("SHEL", 0.22), ("TTE", 0.20), ("BP", 0.18)]:
        e(
            "BN_REFINING_CRACK",
            sym,
            "revenue_demand",
            w,
            0.28,
            f"{sym} integrated downstream benefits from wider crack spreads",
        )
    for sym, w in [("SHEL", 0.24), ("TTE", 0.22), ("EQNR", 0.30)]:
        e(
            "BN_LNG_GLOBAL",
            sym,
            "revenue_demand",
            w,
            0.25,
            f"{sym} major LNG/European gas trading portfolio",
        )

    # US Refiners (Crack spread positive, Brent slightly negative differential if squeezed)
    for sym, w in [("VLO", 0.46), ("MPC", 0.44), ("PSX", 0.38), ("PBF", 0.48), ("DINO", 0.40)]:
        e(
            "BN_REFINING_CRACK",
            sym,
            "revenue_demand",
            w,
            0.18,
            f"{sym} gross refining margin driven by distillate/gasoline cracks",
        )
    for sym, w in [("VLO", 0.22), ("MPC", 0.20), ("PBF", 0.20)]:
        e(
            "BN_JET_FUEL",
            sym,
            "revenue_demand",
            w,
            0.28,
            f"{sym} earns elevated margins on high jet fuel cracks",
        )

    # E&P (Oil & Gas)
    for sym, w in [
        ("COP", 0.44),
        ("EOG", 0.42),
        ("OXY", 0.45),
        ("DVN", 0.44),
        ("FANG", 0.44),
        ("APA", 0.46),
        ("CNQ", 0.40),
        ("SU", 0.38),
    ]:
        e(
            "BN_CRUDE_BRENT",
            sym,
            "revenue_demand",
            w,
            0.20,
            f"{sym} cash flow directly leveraged to crude realizations",
        )
    for sym, w in [("CTRA", 0.34), ("EQT", 0.44), ("AR", 0.46)]:
        e(
            "BN_LNG_GLOBAL",
            sym,
            "revenue_demand",
            w,
            0.26,
            f"{sym} Appalachian gas realization benefits from global LNG pull",
        )
    e(
        "BN_CRUDE_BRENT",
        "CTRA",
        "revenue_demand",
        0.18,
        0.38,
        "Permian liquids share adds oil leverage to Coterra",
    )

    # Oilfield Services (CapEx cycle leverage to oil price)
    for sym, w in [
        ("SLB", 0.36),
        ("HAL", 0.35),
        ("BKR", 0.32),
        ("NOV", 0.34),
        ("RIG", 0.42),
        ("VAL", 0.40),
    ]:
        e(
            "BN_CRUDE_BRENT",
            sym,
            "revenue_demand",
            w,
            0.25,
            f"{sym} drilling/completion demand rises with sustained oil tightness",
        )
    e(
        "BN_LNG_GLOBAL",
        "BKR",
        "revenue_demand",
        0.24,
        0.30,
        "Baker Hughes supplies LNG liquefaction turbomachinery",
    )

    # Semis Equipment (regulatory/export access)
    for sym, w in [
        ("ASML", -0.32),
        ("KLAC", -0.26),
        ("LRCX", -0.30),
        ("AMAT", -0.28),
        ("ENTG", -0.20),
        ("TER", -0.18),
    ]:
        e(
            "BN_EUV_LITHO",
            sym,
            "regulatory_access",
            w,
            0.18,
            f"{sym} faces BIS/export-control revenue cap on advanced tools",
        )

    # Foundry & IDM
    e(
        "BN_FOUNDRY_LEADING",
        "TSM",
        "supply_volume",
        -0.45,
        0.08,
        "Taiwan foundry disruption directly halts TSMC leading-edge wafers",
    )
    e(
        "BN_FOUNDRY_LEADING",
        "UMC",
        "supply_volume",
        -0.30,
        0.22,
        "Taiwan-based UMC exposed to cross-strait operational risk",
    )
    e(
        "BN_FOUNDRY_LEADING",
        "INTC",
        "substitutability",
        0.18,
        0.42,
        "US-based Intel fabs gain strategic alternative value",
    )
    e(
        "BN_FOUNDRY_LEADING",
        "GFS",
        "substitutability",
        0.20,
        0.38,
        "GlobalFoundries US/EU/SG footprint absorbs non-Taiwan demand",
    )
    e(
        "BN_FOUNDRY_LEADING",
        "TXN",
        "substitutability",
        0.10,
        0.48,
        "US analog fabs slightly insulated from Taiwan leading-edge shock",
    )
    e(
        "BN_EUV_LITHO",
        "TSM",
        "regulatory_access",
        -0.20,
        0.18,
        "EUV tool bottlenecks delay TSMC advanced node expansion",
    )
    e(
        "BN_GRID_POWER",
        "TSM",
        "input_cost",
        -0.14,
        0.38,
        "Taiwan industrial power reliability is key fab constraint",
    )
    e(
        "BN_GRID_POWER",
        "INTC",
        "input_cost",
        -0.10,
        0.42,
        "US fab ramps require reliable utility power",
    )

    # Fabless / AI Compute / Analog (exposed to leading-edge foundry & export access)
    for sym, w in [
        ("NVDA", -0.38),
        ("AMD", -0.34),
        ("AVGO", -0.30),
        ("QCOM", -0.28),
        ("MRVL", -0.28),
        ("MPWR", -0.20),
    ]:
        e(
            "BN_FOUNDRY_LEADING",
            sym,
            "supply_volume",
            w,
            0.15,
            f"{sym} depends heavily on TSMC leading-edge wafer/CoWoS supply",
        )
    for sym, w in [("NVDA", -0.24), ("AMD", -0.20), ("AVGO", -0.16), ("QCOM", -0.16)]:
        e(
            "BN_EUV_LITHO",
            sym,
            "regulatory_access",
            w,
            0.22,
            f"{sym} subject to advanced AI/compute export licensing limits",
        )
    for sym, w in [("ADI", -0.14), ("NXPI", -0.14), ("MCHP", -0.14), ("ON", -0.15)]:
        e(
            "BN_FOUNDRY_LEADING",
            sym,
            "supply_volume",
            w,
            0.35,
            f"{sym} automotive/industrial MCU supply sensitive to Asian fabs",
        )

    # Memory / Storage & AI Infra
    e(
        "BN_DRAM_NAND",
        "MU",
        "supply_volume",
        0.28,
        0.25,
        "Memory tightness lifts DRAM/HBM/NAND pricing power for Micron",
    )
    e(
        "BN_DRAM_NAND",
        "WDC",
        "supply_volume",
        0.20,
        0.32,
        "NAND tightness supports Western Digital flash gross margins",
    )
    e(
        "BN_DRAM_NAND",
        "STX",
        "substitutability",
        0.12,
        0.40,
        "Nearline HDD substitutes partially on NAND tightness",
    )
    for sym, w in [("NVDA", -0.20), ("AMD", -0.16), ("SMCI", -0.18), ("DELL", -0.14)]:
        e(
            "BN_DRAM_NAND",
            sym,
            "input_cost",
            w,
            0.28,
            f"{sym} AI server BOM exposed to HBM/DRAM shortage and cost",
        )
    for sym, w in [("ANET", -0.16), ("VRT", -0.14), ("SMCI", -0.20), ("DELL", -0.14)]:
        e(
            "BN_FOUNDRY_LEADING",
            sym,
            "supply_volume",
            w,
            0.25,
            f"{sym} server/networking shipments gated by accelerator wafers",
        )
    e(
        "BN_GRID_POWER",
        "VRT",
        "revenue_demand",
        0.30,
        0.25,
        "Power bottlenecks accelerate data-center power/cooling CapEx",
    )
    e(
        "BN_US_RATES_USD",
        "SNPS",
        "revenue_demand",
        -0.18,
        0.35,
        "EDA software multiple sensitive to real rate tightening",
    )
    e(
        "BN_US_RATES_USD",
        "CDNS",
        "revenue_demand",
        -0.18,
        0.35,
        "EDA software multiple sensitive to real rate tightening",
    )

    # Defense / Aerospace
    for sym, w in [
        ("LMT", 0.24),
        ("NOC", 0.24),
        ("RTX", 0.22),
        ("GD", 0.20),
        ("LHX", 0.20),
        ("HII", 0.22),
        ("LDOS", 0.16),
        ("KTOS", 0.26),
    ]:
        e(
            "CHOKE_TAIWAN_STRAIT",
            sym,
            "revenue_demand",
            w,
            0.30,
            f"{sym} defense demand/backlog rises on Indo-Pacific escalation",
        )
    for sym, w in [("LMT", 0.20), ("NOC", 0.20), ("RTX", 0.22), ("LHX", 0.18)]:
        e(
            "CHOKE_HORMUZ",
            sym,
            "revenue_demand",
            w,
            0.35,
            f"{sym} munitions/air-defense orders rise on Gulf escalation",
        )
    for sym, w in [("BA", -0.18), ("GE", -0.14), ("TDG", -0.10), ("HWM", -0.12)]:
        e(
            "BN_JET_FUEL",
            sym,
            "input_cost",
            w,
            0.38,
            f"{sym} commercial aftermarket/delivery demand softens on fuel spike",
        )
    e(
        "BN_STEEL_IRON",
        "HWM",
        "input_cost",
        -0.16,
        0.35,
        "Specialty alloy/metals inflation pressures aerospace castings",
    )
    e(
        "BN_STEEL_IRON",
        "HII",
        "input_cost",
        -0.16,
        0.38,
        "Shipbuilding margins exposed to marine steel plate costs",
    )
    e(
        "CHOKE_BOSPORUS",
        "GD",
        "revenue_demand",
        0.18,
        0.38,
        "European ground munitions/armor replenishment lifts GD",
    )

    # Airlines (explicit prompt chain: BN_JET_FUEL -> DAL/UAL/AAL/LUV/ALK/JBLU)
    for sym, w in [
        ("DAL", -0.36),
        ("UAL", -0.38),
        ("AAL", -0.44),
        ("LUV", -0.34),
        ("ALK", -0.36),
        ("JBLU", -0.42),
    ]:
        e(
            "BN_JET_FUEL",
            sym,
            "input_cost",
            w,
            0.18,
            f"{sym} operating margin directly compressed by jet fuel spike",
        )

    # Rail & Surface Freight
    for sym, w in [
        ("UNP", -0.14),
        ("NSC", -0.14),
        ("CSX", -0.12),
        ("CP", -0.12),
        ("CNI", -0.12),
        ("FDX", -0.22),
        ("UPS", -0.20),
        ("JBHT", -0.18),
    ]:
        e(
            "BN_CRUDE_BRENT",
            sym,
            "input_cost",
            w,
            0.35,
            f"{sym} diesel/fuel surcharge lag squeezes near-term margin",
        )
    for sym, w in [("UNP", 0.14), ("CP", 0.14), ("CNI", 0.14)]:
        e(
            "BN_FERTILIZER_NITROGEN",
            sym,
            "revenue_demand",
            w,
            0.38,
            f"{sym} carries North American potash/grain railcar volumes",
        )
    for sym, w in [("NSC", 0.12), ("CSX", 0.12)]:
        e(
            "BN_STEEL_IRON",
            sym,
            "revenue_demand",
            w,
            0.40,
            f"{sym} hauls met coal and industrial steel inputs",
        )

    # Fertilizers & Ag
    for sym, w in [("NTR", 0.42), ("MOS", 0.44), ("CF", 0.46)]:
        e(
            "BN_FERTILIZER_NITROGEN",
            sym,
            "revenue_demand",
            w,
            0.20,
            f"{sym} realized nutrient pricing jumps on supply tightening",
        )
    e(
        "BN_LNG_GLOBAL",
        "CF",
        "input_cost",
        -0.22,
        0.30,
        "US gas spikes erode North American nitrogen cost advantage slightly",
    )
    for sym, w in [("ADM", -0.14), ("BG", -0.14)]:
        e(
            "BN_FERTILIZER_NITROGEN",
            sym,
            "input_cost",
            w,
            0.35,
            f"{sym} crop origination/crush faces elevated farmer input stress",
        )
    e(
        "BN_DRY_BULK_FREIGHT",
        "BG",
        "freight_rate",
        0.14,
        0.40,
        "Global grain logistics trader captures export basis volatility",
    )
    e(
        "BN_FERTILIZER_NITROGEN",
        "DE",
        "revenue_demand",
        -0.10,
        0.42,
        "Extreme input costs weigh on farm machinery capex sentiment",
    )

    # Metals / Copper / Iron / Steel / Gold
    for sym, w in [("FCX", 0.46), ("SCCO", 0.48), ("TECK", 0.38)]:
        e(
            "BN_COPPER_METALS",
            sym,
            "revenue_demand",
            w,
            0.18,
            f"{sym} EBITDA highly leveraged to copper supply tightness",
        )
    for sym, w in [("RIO", 0.30), ("BHP", 0.30)]:
        e(
            "BN_COPPER_METALS",
            sym,
            "revenue_demand",
            w,
            0.22,
            f"{sym} diversified copper segment benefits from deficits",
        )
    for sym, w in [("RIO", 0.36), ("BHP", 0.34), ("VALE", 0.44)]:
        e(
            "BN_STEEL_IRON",
            sym,
            "revenue_demand",
            w,
            0.20,
            f"{sym} iron ore seaborne pricing tracks steel/ore tightness",
        )
    for sym, w in [("NUE", 0.34), ("STLD", 0.34), ("CLF", 0.38)]:
        e(
            "BN_STEEL_IRON",
            sym,
            "revenue_demand",
            w,
            0.24,
            f"{sym} domestic steel spreads benefit from supply tightness",
        )
    e(
        "BN_US_RATES_USD",
        "NEM",
        "revenue_demand",
        -0.24,
        0.32,
        "Gold miner valuation sensitive to real yields & USD",
    )
    e(
        "CHOKE_HORMUZ",
        "NEM",
        "revenue_demand",
        0.16,
        0.40,
        "Geopolitical escalation boosts safe-haven gold miners",
    )
    e(
        "CHOKE_TAIWAN_STRAIT",
        "NEM",
        "revenue_demand",
        0.18,
        0.40,
        "Geopolitical shock lifts gold mining cash flow multiples",
    )

    # Uranium & Nuclear
    for sym, w in [("CCJ", 0.46), ("UEC", 0.48), ("NXE", 0.46)]:
        e(
            "BN_URANIUM_NUCLEAR",
            sym,
            "revenue_demand",
            w,
            0.18,
            f"{sym} uranium price leverage on fuel/enrichment scarcity",
        )
    e(
        "BN_URANIUM_NUCLEAR",
        "BWXT",
        "revenue_demand",
        0.24,
        0.30,
        "Nuclear components supplier benefits from reactor buildout",
    )
    e(
        "BN_URANIUM_NUCLEAR",
        "CEG",
        "revenue_demand",
        0.18,
        0.35,
        "Constellation Energy benefits from nuclear scarcity value",
    )

    # Grid / Power / Heavy Industrials
    for sym, w in [("ETN", 0.34), ("HUBB", 0.36), ("PWR", 0.34)]:
        e(
            "BN_GRID_POWER",
            sym,
            "revenue_demand",
            w,
            0.22,
            f"{sym} electrical/transmission backlog driven by grid bottlenecks",
        )
    e(
        "BN_GRID_POWER",
        "CAT",
        "revenue_demand",
        0.20,
        0.32,
        "Power-gen/backup turbines and heavy gear benefit from grid strain",
    )
    e(
        "BN_GRID_POWER",
        "NEE",
        "revenue_demand",
        0.18,
        0.35,
        "Regulated/renewable buildout accelerates on power tightness",
    )
    e(
        "BN_GRID_POWER",
        "CEG",
        "revenue_demand",
        0.28,
        0.28,
        "Baseload merchant power pricing surges in tight grids",
    )
    e(
        "BN_US_RATES_USD",
        "NEE",
        "revenue_demand",
        -0.26,
        0.30,
        "Yield-sensitive utility valuation inversely tracks rates",
    )
    e(
        "BN_COPPER_METALS",
        "ETN",
        "input_cost",
        -0.14,
        0.38,
        "Switchgear/transformer BOM exposed to refined copper spikes",
    )
    e(
        "BN_COPPER_METALS",
        "HUBB",
        "input_cost",
        -0.14,
        0.38,
        "Grid hardware margins sensitive to copper input cost",
    )

    # =========================================================================
    # F. COMMODITY / MACRO ETF -> EQUITY EDGES (56 edges, acyclic!)
    #    (Used in E2 lead-lag alongside equity->equity; no ETF->equity->same ETF!)
    # =========================================================================
    for sym, w in [
        ("XOM", 0.24),
        ("CVX", 0.24),
        ("SHEL", 0.26),
        ("BP", 0.25),
        ("TTE", 0.24),
        ("EQNR", 0.26),
    ]:
        e(
            "BNO",
            sym,
            "revenue_demand",
            w,
            0.25,
            f"Brent crude price move leads {sym} integrated upstream",
        )
    for sym, w in [
        ("COP", 0.28),
        ("EOG", 0.28),
        ("OXY", 0.28),
        ("DVN", 0.28),
        ("FANG", 0.28),
        ("APA", 0.30),
        ("CNQ", 0.26),
        ("SU", 0.25),
    ]:
        e("USO", sym, "revenue_demand", w, 0.22, f"WTI crude move leads {sym} E&P realizations")
    for sym, w in [("SLB", 0.22), ("HAL", 0.22), ("BKR", 0.20), ("RIG", 0.25), ("VAL", 0.24)]:
        e(
            "USO",
            sym,
            "revenue_demand",
            w,
            0.28,
            f"WTI crude strength supports {sym} oilfield service beta",
        )
    for sym, w in [
        ("EQT", 0.30),
        ("AR", 0.30),
        ("CTRA", 0.22),
        ("LNG", 0.22),
        ("KMI", 0.14),
        ("WMB", 0.14),
    ]:
        e(
            "UNG",
            sym,
            "revenue_demand",
            w,
            0.26,
            f"Natural gas move leads {sym} gas/midstream cash flow",
        )
    for sym, w in [("VLO", 0.22), ("MPC", 0.22), ("PSX", 0.20), ("PBF", 0.24), ("DINO", 0.20)]:
        e(
            "UGA",
            sym,
            "revenue_demand",
            w,
            0.26,
            f"Gasoline futures move leads {sym} refining realization",
        )
    for sym, w in [
        ("DAL", -0.20),
        ("UAL", -0.20),
        ("AAL", -0.22),
        ("LUV", -0.18),
        ("ALK", -0.18),
        ("JBLU", -0.20),
    ]:
        e("BNO", sym, "input_cost", w, 0.28, f"Crude rally pressures {sym} fuel cost expectations")
    for sym, w in [("SBLK", 0.32), ("GOGL", 0.32), ("DSX", 0.28), ("GNK", 0.28)]:
        e("BDRY", sym, "freight_rate", w, 0.20, f"Dry bulk FFA index leads {sym} shipping equities")
    for sym, w in [
        ("FRO", 0.22),
        ("STNG", 0.22),
        ("INSW", 0.20),
        ("DHT", 0.20),
        ("ZIM", 0.26),
        ("MATX", 0.20),
    ]:
        e(
            "BOAT",
            sym,
            "freight_rate",
            w,
            0.25,
            f"Global shipping basket leads {sym} spot carrier sentiment",
        )
    e(
        "GLD",
        "NEM",
        "revenue_demand",
        0.42,
        0.15,
        "Gold spot ETF directly leads senior gold miner NEM",
    )
    e("SLV", "FCX", "revenue_demand", 0.18, 0.35, "Silver/industrial metals move co-moves with FCX")
    e("SLV", "SCCO", "revenue_demand", 0.20, 0.35, "Metals complex move co-moves with SCCO")
    e(
        "TLT",
        "NEE",
        "revenue_demand",
        0.24,
        0.30,
        "Long Treasury rally relieves duration-sensitive utility NEE",
    )
    e(
        "TLT",
        "CEG",
        "revenue_demand",
        0.10,
        0.40,
        "Bond yield shifts mildly influence power utility multiples",
    )
    e(
        "UUP",
        "FCX",
        "revenue_demand",
        -0.18,
        0.35,
        "Dollar strength pressures USD-denominated copper miner FCX",
    )
    e("UUP", "NEM", "revenue_demand", -0.20, 0.35, "Dollar strength pressures gold miner NEM")
    e(
        "UUP",
        "VALE",
        "revenue_demand",
        -0.16,
        0.38,
        "Dollar strength weighs on EM iron ore producer VALE",
    )

    # =========================================================================
    # G. EQUITY -> EQUITY UPSTREAM->DOWNSTREAM SUPPLY CHAIN (162 edges)
    # =========================================================================
    # Semi Equipment -> Foundry / Memory (core wafer fab capex chain)
    e(
        "ASML",
        "TSM",
        "supply_volume",
        0.32,
        0.10,
        "ASML is sole EUV supplier for TSMC leading-edge nodes",
    )
    e("ASML", "INTC", "supply_volume", 0.24, 0.15, "ASML high-NA EUV drives Intel foundry roadmap")
    e("ASML", "MU", "supply_volume", 0.20, 0.20, "ASML EUV layers enable Micron HBM/DRAM scaling")
    for eq, w_tsm, w_intc, w_mu, w_nvda in [
        ("KLAC", 0.24, 0.16, 0.18, 0.14),
        ("LRCX", 0.24, 0.16, 0.20, 0.12),
        ("AMAT", 0.24, 0.16, 0.18, 0.14),
        ("ENTG", 0.18, 0.12, 0.14, 0.08),
    ]:
        e(
            eq,
            "TSM",
            "supply_volume",
            w_tsm,
            0.20,
            f"{eq} process tool/material shipments lead TSM output",
        )
        e(eq, "INTC", "supply_volume", w_intc, 0.28, f"{eq} tools feed Intel fab ramps")
        e(eq, "MU", "supply_volume", w_mu, 0.25, f"{eq} etch/metrology/materials feed Micron fabs")
        e(
            eq,
            "NVDA",
            "supply_volume",
            w_nvda,
            0.30,
            f"{eq} leading-edge CapEx signals upstream AI wafer demand",
        )
    e(
        "TER",
        "TSM",
        "supply_volume",
        0.16,
        0.30,
        "Teradyne automated test systems support TSM packaging",
    )
    e("TER", "NVDA", "supply_volume", 0.14, 0.32, "ATE test demand correlates with GPU ramp volume")
    e("TER", "QCOM", "supply_volume", 0.16, 0.30, "Mobile SoC test demand tracks QCOM volume")

    # Foundry -> Fabless / AI Compute / Analog
    for dst, w in [
        ("NVDA", 0.34),
        ("AMD", 0.30),
        ("AVGO", 0.28),
        ("QCOM", 0.26),
        ("MRVL", 0.24),
        ("MPWR", 0.20),
    ]:
        e("TSM", dst, "supply_volume", w, 0.12, f"TSMC is primary leading-edge foundry for {dst}")
    e("UMC", "NXPI", "supply_volume", 0.18, 0.32, "UMC supplies mature-node wafers to NXP")
    e("UMC", "MCHP", "supply_volume", 0.16, 0.35, "UMC supplies specialty/auto MCU wafers")
    e("GFS", "AMD", "supply_volume", 0.16, 0.32, "GlobalFoundries supplies I/O dies for AMD")
    e("GFS", "QCOM", "supply_volume", 0.14, 0.35, "GlobalFoundries supplies RF/transceiver wafers")
    e(
        "TXN",
        "ON",
        "substitutability",
        0.14,
        0.42,
        "Analog power peers share industrial/auto pricing cycle",
    )
    e("TXN", "ADI", "substitutability", 0.16, 0.40, "Analog signal-chain pricing cycle co-movement")

    # EDA -> Fabless Designers
    for eda in ("SNPS", "CDNS"):
        for dst, w in [
            ("NVDA", 0.18),
            ("AMD", 0.16),
            ("AVGO", 0.16),
            ("QCOM", 0.14),
            ("MRVL", 0.14),
        ]:
            e(
                eda,
                dst,
                "revenue_demand",
                w,
                0.28,
                f"{eda} chip-design IP/EDA activity leads {dst} tapeouts",
            )

    # Memory -> AI Compute & Servers
    for dst, w in [("NVDA", 0.22), ("AMD", 0.18), ("SMCI", 0.18), ("DELL", 0.14)]:
        e(
            "MU",
            dst,
            "supply_volume",
            w,
            0.22,
            f"Micron HBM/DRAM supply & cycle leads {dst} AI hardware",
        )
    e(
        "WDC",
        "DELL",
        "supply_volume",
        0.14,
        0.35,
        "SSD/storage shipments feed Dell enterprise systems",
    )
    e(
        "STX",
        "DELL",
        "supply_volume",
        0.14,
        0.35,
        "Nearline HDD drives feed Dell/cloud storage arrays",
    )

    # AI Compute -> Data Center Networking / Power / Servers
    for dst, w in [("ANET", 0.28), ("VRT", 0.28), ("SMCI", 0.32), ("DELL", 0.24)]:
        e(
            "NVDA",
            dst,
            "revenue_demand",
            w,
            0.18,
            f"NVIDIA GPU demand directly pulls {dst} AI rack infrastructure",
        )
    e(
        "AVGO",
        "ANET",
        "supply_volume",
        0.24,
        0.22,
        "Broadcom merchant switch silicon powers Arista Ethernet switches",
    )
    e(
        "AMD",
        "SMCI",
        "revenue_demand",
        0.18,
        0.30,
        "AMD MI-series/EPYC ramps feed Super Micro server shipments",
    )
    e(
        "AMD",
        "DELL",
        "revenue_demand",
        0.16,
        0.32,
        "AMD server CPUs/GPUs flow into Dell enterprise racks",
    )
    e(
        "MRVL",
        "ANET",
        "supply_volume",
        0.16,
        0.30,
        "Marvell optical DSPs connect Arista AI clusters",
    )
    e(
        "VRT",
        "ETN",
        "revenue_demand",
        0.18,
        0.35,
        "Data-center thermal/power buildout pulls Eaton switchgear",
    )

    # Metals / Mining -> Grid / Power / Heavy Industrials (FCX/RIO/BHP -> ETN/HUBB/PWR/CAT)
    for miner in ("FCX", "SCCO"):
        for ind, w in [("ETN", 0.20), ("HUBB", 0.22), ("PWR", 0.18), ("CAT", 0.16)]:
            e(
                miner,
                ind,
                "revenue_demand",
                w,
                0.30,
                f"{miner} copper cycle co-moves with electrification demand at {ind}",
            )
    for miner in ("RIO", "BHP"):
        for ind, w in [("CAT", 0.22), ("ETN", 0.14), ("HUBB", 0.14), ("PWR", 0.14)]:
            e(
                miner,
                ind,
                "revenue_demand",
                w,
                0.32,
                f"{miner} mining CapEx/commodity cycle leads {ind} equipment",
            )
    e(
        "VALE",
        "CAT",
        "revenue_demand",
        0.16,
        0.35,
        "Iron ore CapEx supports heavy mining machinery orders",
    )
    e(
        "TECK",
        "CAT",
        "revenue_demand",
        0.14,
        0.38,
        "Copper/met coal expansion pulls Caterpillar equipment",
    )
    for steel in ("NUE", "STLD", "CLF"):
        e(
            steel,
            "CAT",
            "input_cost",
            -0.10,
            0.38,
            f"{steel} steel price pressure raises machinery BOM at CAT",
        )
        e(
            steel,
            "DE",
            "input_cost",
            -0.10,
            0.38,
            f"{steel} steel price pressure raises ag machinery BOM at DE",
        )
        e(
            steel,
            "PWR",
            "input_cost",
            -0.08,
            0.42,
            f"{steel} structural steel price feeds utility EPC costs",
        )

    # Fertilizers -> Ag Processors & Farm Equipment (prompt example: NTR/MOS/CF -> ADM/BG)
    for fert in ("NTR", "MOS", "CF"):
        e(
            fert,
            "ADM",
            "input_cost",
            -0.14,
            0.35,
            f"{fert} nutrient surge raises upstream farm input cost facing ADM",
        )
        e(
            fert,
            "BG",
            "input_cost",
            -0.14,
            0.35,
            f"{fert} nutrient surge raises upstream farm input cost facing BG",
        )
        e(
            fert,
            "DE",
            "revenue_demand",
            0.12,
            0.40,
            f"{fert} ag-boom pricing correlates with farm equipment cycle",
        )
    e(
        "ADM",
        "UNP",
        "revenue_demand",
        0.14,
        0.38,
        "Grain processing/export volume drives UP railcar demand",
    )
    e(
        "BG",
        "SBLK",
        "revenue_demand",
        0.14,
        0.40,
        "Global grain trade flows lift dry bulk Panamax demand",
    )

    # Tankers / LNG -> Integrated Oil / Refiners (prompt example: LNG/FRO/STNG -> XOM/CVX/VLO)
    for carrier, w_xom, w_cvx, w_vlo in [
        ("LNG", 0.16, 0.14, 0.10),
        ("FRO", 0.14, 0.12, 0.14),
        ("STNG", 0.12, 0.12, 0.16),
    ]:
        e(
            carrier,
            "XOM",
            "freight_rate",
            w_xom,
            0.32,
            f"{carrier} export/tanker tightness signals energy pull for XOM",
        )
        e(
            carrier,
            "CVX",
            "freight_rate",
            w_cvx,
            0.32,
            f"{carrier} export/tanker tightness signals energy pull for CVX",
        )
        e(
            carrier,
            "VLO",
            "freight_rate",
            w_vlo,
            0.32,
            f"{carrier} shipping strength signals refining export margins for VLO",
        )
    e(
        "LNG",
        "SHEL",
        "revenue_demand",
        0.18,
        0.28,
        "Cheniere LNG export demand mirrors Shell global gas portfolio",
    )
    e(
        "FLNG",
        "LNG",
        "freight_rate",
        0.20,
        0.28,
        "LNG carrier rates track US liquefaction export arbitrage",
    )
    e(
        "GLNG",
        "LNG",
        "freight_rate",
        0.16,
        0.32,
        "FLNG vessel utilization tracks global LNG tightness",
    )
    e("DHT", "XOM", "freight_rate", 0.12, 0.35, "VLCC spot demand tracks seaborne crude flows")
    e(
        "INSW",
        "MPC",
        "freight_rate",
        0.12,
        0.35,
        "Product/crude tanker movements reflect US refinery exports",
    )

    # Oilfield Services & E&P -> Refiners / Midstream
    for ep in ("COP", "EOG", "OXY", "FANG"):
        e(
            ep,
            "KMI",
            "revenue_demand",
            0.12,
            0.38,
            f"{ep} basin output drives Gulf Coast midstream volumes",
        )
    e(
        "EQT",
        "WMB",
        "revenue_demand",
        0.20,
        0.30,
        "Appalachian EQT production flows through Williams Transco",
    )
    e(
        "AR",
        "WMB",
        "revenue_demand",
        0.16,
        0.32,
        "Antero gas volume supports Williams gathering throughput",
    )
    e(
        "SLB",
        "HAL",
        "revenue_demand",
        0.16,
        0.35,
        "Global oilfield CapEx cycle leads peer completions",
    )
    e(
        "BKR",
        "LNG",
        "supply_volume",
        0.18,
        0.28,
        "Baker Hughes supplies liquefaction trains to Cheniere",
    )

    # Uranium -> Nuclear Power & Grid
    for u_eq in ("CCJ", "UEC", "NXE"):
        e(
            u_eq,
            "CEG",
            "input_cost",
            0.14,
            0.35,
            f"{u_eq} nuclear scarcity regime reinforces CEG baseload premium",
        )
    e(
        "BWXT",
        "HII",
        "supply_volume",
        0.20,
        0.22,
        "BWXT supplies naval nuclear reactors to Huntington Ingalls",
    )
    e(
        "BWXT",
        "GD",
        "supply_volume",
        0.18,
        0.25,
        "BWXT supplies submarine nuclear propulsion to GD Electric Boat",
    )
    e(
        "ETN",
        "PWR",
        "supply_volume",
        0.20,
        0.28,
        "Eaton switchgear equipment feeds Quanta utility EPC projects",
    )
    e(
        "HUBB",
        "PWR",
        "supply_volume",
        0.20,
        0.28,
        "Hubbell grid connectors/insulators feed Quanta line builds",
    )
    e(
        "PWR",
        "NEE",
        "supply_volume",
        0.16,
        0.32,
        "EPC transmission capacity enables NextEra renewable connects",
    )

    # Aerospace Engines / Parts -> Airframe / Defense -> Airlines
    e(
        "GE",
        "BA",
        "supply_volume",
        0.26,
        0.18,
        "GE/CFM engines gate Boeing narrowbody/widebody deliveries",
    )
    e(
        "RTX",
        "BA",
        "supply_volume",
        0.22,
        0.22,
        "RTX avionics/interiors/PW engines supply Boeing production",
    )
    e(
        "HWM",
        "GE",
        "supply_volume",
        0.24,
        0.18,
        "Howmet turbine airfoils/castings gate GE Aerospace engines",
    )
    e(
        "HWM",
        "RTX",
        "supply_volume",
        0.22,
        0.20,
        "Howmet forged aerospace parts supply Pratt & Whitney",
    )
    e(
        "TDG",
        "BA",
        "supply_volume",
        0.16,
        0.30,
        "TransDigm proprietary flight components supply OEM/aftermarket",
    )
    e(
        "TDG",
        "GE",
        "revenue_demand",
        0.16,
        0.32,
        "Commercial flight-hour aftermarket cycle links TDG and GE",
    )
    e(
        "BA",
        "DAL",
        "supply_volume",
        0.12,
        0.38,
        "Aircraft delivery cadence constrains Delta fleet renewal",
    )
    e("BA", "UAL", "supply_volume", 0.14, 0.35, "Boeing delays constrain United capacity growth")
    e("BA", "LUV", "supply_volume", 0.22, 0.22, "Southwest operates an all-Boeing 737 fleet")
    e(
        "BA",
        "ALK",
        "supply_volume",
        0.18,
        0.28,
        "Alaska Air relies heavily on Boeing 737 deliveries",
    )
    e(
        "LMT",
        "LHX",
        "revenue_demand",
        0.18,
        0.30,
        "Prime defense backlog pulls L3Harris mission electronics",
    )
    e("NOC", "LHX", "revenue_demand", 0.16, 0.32, "Space/strategic programs pull L3Harris payloads")
    e(
        "RTX",
        "KTOS",
        "substitutability",
        0.12,
        0.42,
        "Autonomous/attritable systems share missile-defense budget",
    )
    e(
        "GD",
        "LDOS",
        "revenue_demand",
        0.12,
        0.40,
        "Defense IT/C4ISR services track prime program awards",
    )

    # Rail / Freight Interlinks
    e("UNP", "JBHT", "supply_volume", 0.24, 0.25, "Intermodal rail line-haul partner to J.B. Hunt")
    e("NSC", "JBHT", "supply_volume", 0.20, 0.28, "Eastern intermodal rail partner to J.B. Hunt")
    e(
        "FDX",
        "UPS",
        "revenue_demand",
        0.18,
        0.35,
        "Global parcel volume & pricing cycle co-movement",
    )

    # =========================================================================
    # H. EQUITY -> CORE SECTOR ETFs (weighted constituent mapping, 114 edges)
    #    (STRICTLY disjoint from Section F so zero ETF->equity->same ETF cycles!)
    # =========================================================================
    for sym, w in [
        ("XOM", 0.22),
        ("CVX", 0.18),
        ("COP", 0.10),
        ("EOG", 0.08),
        ("SLB", 0.08),
        ("MPC", 0.08),
        ("PSX", 0.07),
        ("VLO", 0.07),
        ("OXY", 0.06),
        ("WMB", 0.06),
        ("KMI", 0.05),
    ]:
        e(sym, "XLE", "revenue_demand", w, 0.15, f"{sym} is a major XLE index constituent")
    for sym, w in [
        ("COP", 0.12),
        ("EOG", 0.12),
        ("OXY", 0.11),
        ("DVN", 0.10),
        ("FANG", 0.11),
        ("APA", 0.09),
        ("EQT", 0.09),
        ("AR", 0.09),
        ("CTRA", 0.09),
    ]:
        e(sym, "XOP", "revenue_demand", w, 0.20, f"{sym} drives XOP E&P equal-weight basket")
    for sym, w in [
        ("SLB", 0.24),
        ("HAL", 0.18),
        ("BKR", 0.16),
        ("NOV", 0.12),
        ("RIG", 0.10),
        ("VAL", 0.10),
    ]:
        e(sym, "OIH", "revenue_demand", w, 0.15, f"{sym} is a core OIH oil services constituent")
    for sym, w in [
        ("LMT", 0.16),
        ("RTX", 0.16),
        ("NOC", 0.12),
        ("GD", 0.11),
        ("BA", 0.12),
        ("GE", 0.14),
        ("LHX", 0.09),
        ("TDG", 0.09),
        ("HWM", 0.07),
        ("HII", 0.06),
    ]:
        e(
            sym,
            "ITA",
            "revenue_demand",
            w,
            0.18,
            f"{sym} is a core ITA aerospace & defense constituent",
        )
    for sym, w in [
        ("DAL", 0.20),
        ("UAL", 0.20),
        ("AAL", 0.16),
        ("LUV", 0.18),
        ("ALK", 0.12),
        ("JBLU", 0.10),
    ]:
        e(sym, "JETS", "revenue_demand", w, 0.15, f"{sym} is a core JETS airline constituent")
    for sym, w in [
        ("NVDA", 0.20),
        ("TSM", 0.14),
        ("AVGO", 0.11),
        ("ASML", 0.08),
        ("AMD", 0.08),
        ("KLAC", 0.07),
        ("LRCX", 0.07),
        ("AMAT", 0.07),
        ("MU", 0.07),
        ("QCOM", 0.07),
        ("MRVL", 0.06),
        ("INTC", 0.05),
    ]:
        e(sym, "SMH", "revenue_demand", w, 0.15, f"{sym} is a major SMH semiconductor constituent")
    for sym, w in [
        ("NVDA", 0.12),
        ("AVGO", 0.10),
        ("AMD", 0.09),
        ("QCOM", 0.09),
        ("TXN", 0.08),
        ("ADI", 0.07),
        ("NXPI", 0.06),
        ("MCHP", 0.06),
        ("ON", 0.06),
        ("MPWR", 0.05),
        ("MU", 0.07),
        ("MRVL", 0.06),
        ("INTC", 0.06),
        ("KLAC", 0.05),
        ("LRCX", 0.05),
        ("AMAT", 0.05),
    ]:
        e(
            sym,
            "SOXX",
            "revenue_demand",
            w,
            0.18,
            f"{sym} is a major SOXX semiconductor constituent",
        )

    # Core sector ETFs -> Broad Equity ETFs (acyclic roll-up)
    e(
        "SMH",
        "QQQ",
        "revenue_demand",
        0.24,
        0.22,
        "Semiconductors are major growth/CapEx engine of Nasdaq-100",
    )
    e(
        "SOXX",
        "QQQ",
        "revenue_demand",
        0.18,
        0.25,
        "Broad semiconductor index tracks tech benchmark QQQ",
    )
    e("QQQ", "SPY", "revenue_demand", 0.42, 0.20, "Mega-cap tech/semis drive S&P 500 index weight")
    e("XLE", "SPY", "revenue_demand", 0.10, 0.35, "Energy sector contributes to S&P 500 earnings")
    e(
        "ITA",
        "SPY",
        "revenue_demand",
        0.08,
        0.40,
        "Aerospace & defense industrial contribution to S&P 500",
    )
    e(
        "ANET",
        "QQQ",
        "revenue_demand",
        0.06,
        0.38,
        "AI networking growth exposure inside tech benchmarks",
    )
    e("SNPS", "QQQ", "revenue_demand", 0.06, 0.38, "EDA software constituent in Nasdaq-100")
    e("CDNS", "QQQ", "revenue_demand", 0.06, 0.38, "EDA software constituent in Nasdaq-100")
    e(
        "CAT",
        "SPY",
        "revenue_demand",
        0.05,
        0.42,
        "Heavy industrial bellwether reflects global cycle",
    )
    e(
        "UNP",
        "SPY",
        "revenue_demand",
        0.04,
        0.45,
        "Rail freight volume tracks US industrial activity",
    )

    return edges


def _assemble_graph(
    nodes: Sequence[LeontiefV6Node],
    edges: Sequence[LeontiefV6Edge],
    *,
    schema_version: str = "leontief-v6-titan-1.0.0",
) -> LeontiefV6Graph:
    """Validate via rustworkx, construct dense float64 ``W_0`` and ``W_lead_lag``."""
    node_ids = tuple(n.node_id for n in nodes)
    node_index = {nid: i for i, nid in enumerate(node_ids)}
    node_types: dict[str, NodeType] = {n.node_id: n.node_type for n in nodes}
    n = len(nodes)

    if len(node_index) != n:
        raise ValueError("Duplicate node_id detected in Leontief v6 graph")

    # Validate topology in rustworkx PyDiGraph
    rx_graph: rx.PyDiGraph[str, LeontiefV6Edge] = rx.PyDiGraph()
    rx_idx = {nid: rx_graph.add_node(nid) for nid in node_ids}
    W_0 = np.zeros((n, n), dtype=np.float64)
    W_ll = np.zeros((n, n), dtype=np.float64)
    equity_mask = np.array([nd.node_type == "equity" for nd in nodes], dtype=np.bool_)
    ch_counts: Counter[str] = Counter()

    for edge in edges:
        if edge.src not in node_index or edge.dst not in node_index:
            raise ValueError(f"Edge references unknown node: {edge.src}->{edge.dst}")
        rx_graph.add_edge(rx_idx[edge.src], rx_idx[edge.dst], edge)
        dst_i = node_index[edge.dst]
        src_i = node_index[edge.src]
        W_0[dst_i, src_i] = float(edge.signed_weight)
        ch_counts[edge.channel] += 1
        # Lead-lag matrix strictly keeps (equity -> equity) and (etf/commodity -> equity)
        src_type = node_types[edge.src]
        dst_type = node_types[edge.dst]
        if dst_type == "equity" and src_type in ("equity", "etf"):
            W_ll[dst_i, src_i] = float(edge.signed_weight)

    assert rx_graph.num_nodes() == n
    assert rx_graph.num_edges() == len(edges)

    return LeontiefV6Graph(
        schema_version=schema_version,
        nodes=tuple(nodes),
        edges=tuple(edges),
        node_ids=node_ids,
        node_index=node_index,
        node_types=node_types,
        W_0=W_0,
        w0_sha256=_matrix_sha256(W_0),
        rho_w0=_spectral_radius(W_0),
        channel_counts=dict(sorted(ch_counts.items())),
        W_lead_lag=W_ll,
        equity_mask=equity_mask,
    )


def build_leontief_v6_graph() -> LeontiefV6Graph:
    """Build the frozen structural Leontief v6 graph with zero return fitting."""
    nodes = _build_nodes()
    edges = _build_edges({nd.node_id for nd in nodes})
    return _assemble_graph(nodes, edges)


def save_leontief_v6(graph: LeontiefV6Graph, path: Path = DEFAULT_FROZEN_PATH) -> Path:
    """Serialize frozen Leontief v6 graph and provenance metadata to JSON."""
    node_type_counts = dict(sorted(Counter(nd.node_type for nd in graph.nodes).items()))
    payload: dict[str, Any] = {
        "schema_version": graph.schema_version,
        "provenance_audit": {
            "frozen_before_returns": True,
            "consulted_historical_returns": False,
            "sign_convention": (
                "+1.0 shock at disruption/chokepoint/port/bottleneck = disruption/tightening/"
                "cost spike; + at equity/ETF = positive price/earnings impact; - = negative "
                "margin/output impact."
            ),
            "sources": [
                "EIA World Oil Transit Chokepoints",
                "IMF PortWatch Maritime Chokepoints & Ports",
                "UNCTAD Review of Maritime Transport",
                "Public semiconductor equipment/foundry/packaging/EDA disclosures",
                "U.S. DOC BIS Export Administration Regulations",
                "Public energy, shipping, defense, ag/fertilizer, metals & grid supply chains",
            ],
        },
        "n_nodes": len(graph.nodes),
        "n_edges": len(graph.edges),
        "w0_sha256": graph.w0_sha256,
        "rho_w0": round(graph.rho_w0, 8),
        "rho_lead_lag": round(_spectral_radius(graph.W_lead_lag), 8),
        "max_spectral_radius_cap": MAX_SPECTRAL_RADIUS_CAP,
        "node_type_counts": node_type_counts,
        "channel_counts": graph.channel_counts,
        "nodes": [
            {
                "node_id": nd.node_id,
                "node_type": nd.node_type,
                "cluster": nd.cluster,
                "name": nd.name,
                "region": nd.region,
            }
            for nd in graph.nodes
        ],
        "edges": [
            {
                "src": ed.src,
                "dst": ed.dst,
                "channel": ed.channel,
                "signed_weight": ed.signed_weight,
                "substitutability_sigma": ed.substitutability_sigma,
                "rationale": ed.rationale,
            }
            for ed in graph.edges
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def load_leontief_v6(path: Path = DEFAULT_FROZEN_PATH) -> LeontiefV6Graph:
    """Load and SHA-256 verify the frozen Leontief v6 graph from JSON."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    nodes = [
        LeontiefV6Node(
            node_id=str(nd["node_id"]),
            node_type=nd["node_type"],
            cluster=str(nd["cluster"]),
            name=str(nd["name"]),
            region=str(nd.get("region", "GLOBAL")),
        )
        for nd in raw["nodes"]
    ]
    edges = [
        LeontiefV6Edge(
            src=str(ed["src"]),
            dst=str(ed["dst"]),
            channel=ed["channel"],
            signed_weight=float(ed["signed_weight"]),
            substitutability_sigma=float(ed["substitutability_sigma"]),
            rationale=str(ed["rationale"]),
        )
        for ed in raw["edges"]
    ]
    graph = _assemble_graph(
        nodes, edges, schema_version=str(raw.get("schema_version", "leontief-v6-titan-1.0.0"))
    )
    expected_sha = str(raw["w0_sha256"])
    if graph.w0_sha256 != expected_sha:
        raise ValueError(
            f"W_0 SHA-256 tamper/mismatch: computed={graph.w0_sha256} expected={expected_sha}"
        )
    return graph


def _sigmoid_clamped(z: float) -> float:
    zc = max(-20.0, min(20.0, float(z)))
    return 1.0 / (1.0 + math.exp(-zc))


def compute_effective_matrix(
    graph: LeontiefV6Graph,
    z_tightness: float = 0.0,
    alpha: float = 0.0,
    gamma: float = 0.65,
) -> tuple[NDArray[np.float64], float, float]:
    """Compute state-dependent ``W_eff`` and spectrally clamped ``gamma_eff``.

    Guarantees ``rho(gamma_eff * W_eff) <= 0.90`` for ALL finite ``z_tightness`` and ``alpha``.
    Returns ``(W_eff, gamma_eff, rho_eff)``.
    """
    scale = 1.0 + float(alpha) * _sigmoid_clamped(z_tightness)
    W_eff = graph.W_0 * scale
    rho = _spectral_radius(W_eff)
    g = float(gamma)
    gamma_eff = min(g, MAX_SPECTRAL_RADIUS_CAP / rho) if rho > 1e-12 else g
    rho_eff = gamma_eff * rho
    return W_eff, gamma_eff, rho_eff


def propagate_shock(
    graph: LeontiefV6Graph,
    shock_node: str,
    magnitude: float = 1.0,
    z_tightness: float = 0.0,
    alpha: float = 0.0,
    gamma: float = 0.65,
) -> dict[str, float]:
    """Solve ``(I - gamma_eff * W_eff) @ dx = s_0`` for a shock injected at ``shock_node``."""
    if shock_node not in graph.node_index:
        raise KeyError(f"Unknown shock_node: {shock_node!r}")
    W_eff, gamma_eff, _ = compute_effective_matrix(
        graph, z_tightness=z_tightness, alpha=alpha, gamma=gamma
    )
    n = len(graph.node_ids)
    s_0 = np.zeros(n, dtype=np.float64)
    s_0[graph.node_index[shock_node]] = float(magnitude)
    A = np.eye(n, dtype=np.float64) - gamma_eff * W_eff
    dx = np.linalg.solve(A, s_0)
    return {nid: float(dx[i]) for i, nid in enumerate(graph.node_ids)}


def propagate_lead_lag(
    graph: LeontiefV6Graph,
    upstream_returns: Mapping[str, float],
    z_tightness: float = 0.0,
    alpha: float = 0.0,
    gamma: float = 0.50,
) -> dict[str, float]:
    """Propagate continuous ``t-1`` upstream returns to downstream equities.

    Strictly uses ``equity -> equity`` and ``commodity/ETF -> equity`` edges in ``W_0``.
    Returns pure multi-hop downstream spillover ``((I - gamma_eff * W_ll_eff)^-1 - I) @ s``
    keyed by equity ticker so upstream nodes never echo their own ``t-1`` return.
    """
    scale = 1.0 + float(alpha) * _sigmoid_clamped(z_tightness)
    W_sub = graph.W_lead_lag * scale
    rho = _spectral_radius(W_sub)
    g = float(gamma)
    gamma_eff = min(g, MAX_SPECTRAL_RADIUS_CAP / rho) if rho > 1e-12 else g

    n = len(graph.node_ids)
    s = np.zeros(n, dtype=np.float64)
    for sym, ret in upstream_returns.items():
        idx = graph.node_index.get(sym)
        if idx is None or not math.isfinite(float(ret)):
            continue
        if graph.node_types[sym] in ("equity", "etf"):
            s[idx] = float(ret)

    rhs = gamma_eff * (W_sub @ s)
    if not np.any(rhs):
        return {nid: 0.0 for nid in graph.node_ids if graph.node_types[nid] == "equity"}
    A = np.eye(n, dtype=np.float64) - gamma_eff * W_sub
    dx = np.linalg.solve(A, rhs)
    return {
        nid: float(dx[i])
        for i, nid in enumerate(graph.node_ids)
        if graph.node_types[nid] == "equity"
    }


def build_equity_edge_matrix(
    graph: LeontiefV6Graph,
    equity_symbols: Sequence[str],
) -> NDArray[np.float64]:
    """Return ``(M, M)`` submatrix ``M[dst_i, src_i] = W_0[dst, src]`` for fast ``E2`` lead-lag."""
    m = len(equity_symbols)
    out = np.zeros((m, m), dtype=np.float64)
    present: list[tuple[int, int]] = []
    for i, sym in enumerate(equity_symbols):
        idx = graph.node_index.get(sym)
        if idx is not None:
            present.append((i, idx))
    for dst_i, dst_g in present:
        for src_i, src_g in present:
            if dst_i != src_i:
                out[dst_i, src_i] = graph.W_0[dst_g, src_g]
    return out


# =============================================================================
# Audited T_k-Stratified Shock Registry
# =============================================================================

_SEVERITY_MAGNITUDE: dict[str, float] = {
    "CRITICAL": 1.00,
    "RED": 0.90,
    "HIGH": 0.75,
    "ORANGE": 0.65,
    "MEDIUM": 0.50,
}

_PW_STRAIT_MAP: dict[str, str] = {
    "Strait of Hormuz": "CHOKE_HORMUZ",
    "Suez Canal": "CHOKE_SUEZ",
    "Bab el-Mandeb": "CHOKE_BAB_EL_MANDEB",
    "Malacca Strait": "CHOKE_MALACCA",
    "Strait of Malacca": "CHOKE_MALACCA",
    "Panama Canal": "CHOKE_PANAMA",
    "Bosporus": "CHOKE_BOSPORUS",
    "Kerch Strait": "CHOKE_BOSPORUS",
    "Taiwan Strait": "CHOKE_TAIWAN_STRAIT",
    "Luzon Strait": "CHOKE_TAIWAN_STRAIT",
    "Bohai Strait": "PORT_SHANGHAI",
    "Dover Strait": "PORT_ROTTERDAM",
    "Danish Straits": "CHOKE_DANISH_STRAITS",
    "Makassar Strait": "CHOKE_MALACCA",
    "Mindoro Strait": "CHOKE_MALACCA",
    "Windward Passage": "CHOKE_PANAMA",
    "Strait of Gibraltar": "CHOKE_GIBRALTAR",
    "Cape of Good Hope": "CHOKE_CAPE_GOOD_HOPE",
}


def _parse_iso_dt_utc(raw: str) -> datetime:
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _in_bbox(
    lat: float | None,
    lon: float | None,
    lat_min: float,
    lat_max: float,
    lon_min: float,
    lon_max: float,
) -> bool:
    if lat is None or lon is None:
        return False
    return lat_min <= lat <= lat_max and lon_min <= lon <= lon_max


def _map_shock_to_node(
    source: str,
    theater: str,
    desc: str,
    lat: float | None,
    lon: float | None,
    valid_nodes: set[str],
    pw_meta: dict[str, dict[str, Any]],
    event_id: str,
) -> str | None:
    """Conservatively map a physical/regulatory/PortWatch shock to a Leontief v6 node."""
    dl = desc.lower()
    th = theater.strip()

    if source in ("primary_onset_exact_utc", "primary_onset_date_only"):
        if "bis" in dl or "chip" in dl or "export control" in dl:
            return "BN_EUV_LITHO"
        if "grain" in dl:
            return "BN_FERTILIZER_NITROGEN"
        if th == "middle_east_hormuz":
            return "CHOKE_HORMUZ"
        if th == "red_sea_suez":
            return "CHOKE_SUEZ" if ("suez" in dl or "ever given" in dl) else "CHOKE_BAB_EL_MANDEB"
        if th == "taiwan_strait_east_asia":
            return "CHOKE_TAIWAN_STRAIT"
        if th == "eastern_europe_black_sea":
            return "CHOKE_BOSPORUS"
        if th == "baltic":
            return "CHOKE_DANISH_STRAITS"
        if th == "latam_caribbean":
            return "CHOKE_PANAMA"
        return None

    if source == "federal_register_bis_ofac":
        if th == "global_energy_ofac":
            return "BN_CRUDE_BRENT"
        if th == "global_semis_bis":
            if "memory" in dl or "dram" in dl or "hbm" in dl:
                return "BN_DRAM_NAND"
            if "foundry" in dl or "advanced computing" in dl:
                return "BN_FOUNDRY_LEADING"
            return "BN_EUV_LITHO"
        return None

    if source in ("sec_8k_material_event", "sec_8k_supply_shock"):
        if ":" in th:
            sym = th.split(":", 1)[1].strip().upper()
            if sym in valid_nodes:
                return sym
        return None

    if source == "asam_maritime_attack":
        if th == "middle_east_hormuz":
            return "CHOKE_HORMUZ"
        if th == "red_sea_suez":
            if lat is not None and lat >= 27.0:
                return "CHOKE_SUEZ"
            return "CHOKE_BAB_EL_MANDEB"
        if th == "malacca_se_asia":
            if _in_bbox(lat, lon, 0.5, 2.2, 102.8, 104.8):
                return "PORT_SINGAPORE"
            return "CHOKE_MALACCA"
        if th == "eastern_europe_black_sea":
            return "CHOKE_BOSPORUS"
        if th == "baltic":
            return "CHOKE_DANISH_STRAITS"
        if th == "latam_caribbean":
            if _in_bbox(lat, lon, 4.0, 14.0, -86.0, -74.0):
                return "CHOKE_PANAMA"
            return None
        # Check proximity of other maritime subregions to strategic chokepoints/ports
        if _in_bbox(lat, lon, 34.5, 37.5, -8.0, -3.5):
            return "CHOKE_GIBRALTAR"
        if _in_bbox(lat, lon, -36.5, -31.5, 16.0, 23.0):
            return "CHOKE_CAPE_GOOD_HOPE"
        if _in_bbox(lat, lon, 21.5, 26.5, 117.0, 123.0):
            return "CHOKE_TAIWAN_STRAIT"
        if _in_bbox(lat, lon, 23.0, 26.5, 55.0, 58.0):
            return "PORT_FUJAIRAH"
        if _in_bbox(lat, lon, 27.5, 31.0, -97.0, -92.0):
            return "PORT_HOUSTON"
        if _in_bbox(lat, lon, 50.5, 53.5, 2.0, 6.0):
            return "PORT_ROTTERDAM"
        if _in_bbox(lat, lon, 29.5, 33.0, 120.0, 124.0):
            return "PORT_SHANGHAI"
        return None

    if source == "portwatch_structural_drop":
        return _PW_STRAIT_MAP.get(th)

    if source == "portwatch_disruption_db":
        pw_id = event_id.removeprefix("pw_disr_")
        meta = pw_meta.get(pw_id, {})
        ev_name = str(meta.get("eventname") or "").upper()
        n_ports = int(meta.get("n_affectedports") or 0)
        country = str(meta.get("country") or "").lower()
        ev_type = str(meta.get("eventtype") or "")

        if "HORMUZ" in ev_name:
            return "CHOKE_HORMUZ"
        if "RED SEA" in ev_name or "BAB" in ev_name:
            return "CHOKE_BAB_EL_MANDEB"
        if "SUEZ" in ev_name or "EVER GIVEN" in ev_name:
            return "CHOKE_SUEZ"
        if "PANAMA" in ev_name:
            return "CHOKE_PANAMA"
        if "US PORTS STRIKE" in ev_name:
            return "PORT_HOUSTON"
        if "FRANCIS SCOTT KEY" in ev_name or "BALTIMORE" in ev_name:
            return "BN_CONTAINER_FREIGHT"

        # Require affected port exposure for generic natural hazard events
        if n_ports <= 0:
            return None

        if "taiwan" in country:
            return "PORT_KAOHSIUNG" if ev_type in ("TC", "EQ") else "CHOKE_TAIWAN_STRAIT"
        if "china" in country:
            if _in_bbox(lat, lon, 20.0, 27.0, 115.0, 123.5):
                return "CHOKE_TAIWAN_STRAIT"
            return "PORT_SHANGHAI"
        if any(
            c in country for c in ("singapore", "malaysia", "indonesia", "philippines", "vietnam")
        ):
            if _in_bbox(lat, lon, -2.0, 5.0, 99.0, 106.0):
                return "PORT_SINGAPORE"
            return "CHOKE_MALACCA"
        if any(c in country for c in ("united states", "mexico", "bahamas", "cuba", "nicaragua")):
            if _in_bbox(lat, lon, 7.0, 15.0, -86.0, -76.0):
                return "CHOKE_PANAMA"
            if _in_bbox(lat, lon, 18.0, 32.0, -98.0, -80.0):
                return "PORT_HOUSTON"
            return "BN_CONTAINER_FREIGHT"
        if any(
            c in country for c in ("netherlands", "belgium", "united kingdom", "france", "germany")
        ):
            return "PORT_ROTTERDAM"
        if any(c in country for c in ("spain", "morocco", "portugal", "italy", "greece")):
            return "CHOKE_GIBRALTAR"
        if any(c in country for c in ("türkiye", "turkey", "ukraine", "romania", "bulgaria")):
            return "CHOKE_BOSPORUS"
        if any(c in country for c in ("oman", "iran", "uae", "saudi", "yemen")):
            return "CHOKE_HORMUZ" if (lon is not None and lon >= 52.0) else "CHOKE_BAB_EL_MANDEB"
        if ev_type == "DR":
            return "BN_FERTILIZER_NITROGEN"
        if any(
            c in country
            for c in (
                "india",
                "sri lanka",
                "bangladesh",
                "mozambique",
                "south africa",
                "peru",
                "chile",
                "japan",
                "korea",
            )
        ):
            return "BN_DRY_BULK_FREIGHT" if ev_type == "DR" else "BN_CONTAINER_FREIGHT"
        return "BN_CONTAINER_FREIGHT"

    return None


def _weekday_calendar(start: date, end: date) -> list[date]:
    """Generate reference Monday-Friday weekday calendar spanning ``[start, end]``."""
    out: list[date] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _next_trading_day(d: date, td_set: set[date]) -> date:
    cur = d
    while cur not in td_set:
        cur += timedelta(days=1)
    return cur


def deduplicate_non_overlapping(
    shocks: Sequence[Mapping[str, Any]],
    trading_dates: Sequence[date | str],
    min_gap_td: int = 5,
) -> list[dict[str, Any]]:
    """Keep shocks separated by ``>= min_gap_td`` trading days within each ``tk_stratum``.

    When multiple shocks fall on the same trading date within a stratum, keeps the
    highest-magnitude shock (tie-break lexicographically on ``event_id``).
    """
    td_list = sorted(
        {d if isinstance(d, date) else date.fromisoformat(str(d)[:10]) for d in trading_dates}
    )
    if not td_list:
        return []
    td_idx = {d: i for i, d in enumerate(td_list)}
    td_set = set(td_list)
    max_td = td_list[-1]

    # Sort deterministically by (stratum, effective_trade_date, -magnitude, event_id)
    keyed: list[tuple[str, date, float, str, dict[str, Any]]] = []
    for row in shocks:
        d_raw = row["effective_trade_date"]
        d_obj = d_raw if isinstance(d_raw, date) else date.fromisoformat(str(d_raw)[:10])
        if d_obj > max_td:
            continue
        eff_td = _next_trading_day(d_obj, td_set) if d_obj not in td_set else d_obj
        keyed.append(
            (
                str(row["tk_stratum"]),
                eff_td,
                -float(row.get("shock_magnitude", 0.0)),
                str(row["event_id"]),
                dict(row),
            )
        )
    keyed.sort(key=lambda x: (x[0], x[1], x[2], x[3]))

    kept: list[dict[str, Any]] = []
    last_idx_by_stratum: dict[str, int] = {}
    for stratum, eff_td, _, _, row_dict in keyed:
        cur_i = td_idx[eff_td]
        prev_i = last_idx_by_stratum.get(stratum)
        if prev_i is None or (cur_i - prev_i) >= min_gap_td:
            kept.append(row_dict)
            last_idx_by_stratum[stratum] = cur_i
    return kept


def build_audited_shocks_parquet(
    graph: LeontiefV6Graph,
    *,
    physical_shocks_path: Path = V5_PHYSICAL_SHOCKS_PATH,
    portwatch_disruptions_path: Path = V5_PORTWATCH_DISRUPTIONS_PATH,
    output_path: Path = DEFAULT_SHOCKS_OUT_PATH,
) -> dict[str, Any]:
    """Audit, map, ``T_k``-stratify, and deduplicate shocks to Parquet."""
    valid_nodes = set(graph.node_ids)
    pw_table = pq.read_table(portwatch_disruptions_path)
    pw_meta = {str(r["eventid"]): r for r in pw_table.to_pylist()}

    ps_table = pq.read_table(physical_shocks_path)
    ps_rows = ps_table.to_pylist()

    audited: list[dict[str, Any]] = []
    skipped_unmappable = 0

    for r in ps_rows:
        source = str(r["source"])
        event_id = str(r["event_id"])
        theater = str(r.get("theater_or_node") or "")
        desc = str(r.get("description") or "")
        lat = float(r["lat"]) if r.get("lat") is not None else None
        lon = float(r["lon"]) if r.get("lon") is not None else None
        severity = str(r.get("severity") or "MEDIUM").upper()
        sha256_ref = str(r.get("sha256_ref") or "")

        leontief_node = _map_shock_to_node(
            source, theater, desc, lat, lon, valid_nodes, pw_meta, event_id
        )
        if leontief_node is None:
            skipped_unmappable += 1
            continue

        event_dt_utc = _parse_iso_dt_utc(str(r["event_time_utc"]))
        event_date = event_dt_utc.date()

        if source in ("portwatch_structural_drop", "portwatch_disruption_db"):
            tk_stratum = "portwatch_tuesday_tk"
            tk_dt_utc = portwatch_publication_t_k_utc(event_date)
            effective_trade_date = portwatch_first_tradable_date(event_date)
            # Fail-closed no-lookahead invariant check
            if effective_trade_date <= event_date + timedelta(days=1):
                raise AssertionError(
                    f"PortWatch T_k violation on {event_id}: "
                    f"event_date={event_date} effective_trade_date={effective_trade_date}"
                )
        else:
            tk_stratum = "immediate_tk"
            raw_tk_dt = _parse_iso_dt_utc(str(r["published_t_k_utc"]))
            # Enforce T_k >= T_v strictly
            tk_dt_utc = max(raw_tk_dt, event_dt_utc)
            effective_trade_date = edgar_first_tradable_date(tk_dt_utc)

        mag = _SEVERITY_MAGNITUDE.get(severity, 0.50)
        audited.append(
            {
                "event_id": event_id,
                "source": source,
                "tk_stratum": tk_stratum,
                "leontief_node": leontief_node,
                "node_type": graph.node_types[leontief_node],
                "event_date": event_date,
                "event_time_utc": event_dt_utc.isoformat(),
                "published_t_k_utc": tk_dt_utc.isoformat(),
                "effective_trade_date": effective_trade_date,
                "lag_days": int((effective_trade_date - event_date).days),
                "severity": severity,
                "shock_magnitude": float(mag),
                "theater_or_node": theater,
                "sha256_ref": sha256_ref,
                "description": desc[:500],
            }
        )

    audited.sort(key=lambda x: (x["tk_stratum"], x["effective_trade_date"], x["event_id"]))

    # Compute is_non_overlap_5td against reference weekday calendar
    if audited:
        min_d = min(row["effective_trade_date"] for row in audited)
        max_d = max(row["effective_trade_date"] for row in audited) + timedelta(days=14)
        cal = _weekday_calendar(min_d, max_d)
        non_overlap = deduplicate_non_overlapping(audited, cal, min_gap_td=5)
        non_overlap_keys = {(r["tk_stratum"], r["event_id"]) for r in non_overlap}
    else:
        non_overlap_keys = set()

    for row in audited:
        row["is_non_overlap_5td"] = (row["tk_stratum"], row["event_id"]) in non_overlap_keys

    # Write Parquet with explicit schema
    schema = pa.schema(
        [
            ("event_id", pa.string()),
            ("source", pa.string()),
            ("tk_stratum", pa.string()),
            ("leontief_node", pa.string()),
            ("node_type", pa.string()),
            ("event_date", pa.date32()),
            ("event_time_utc", pa.string()),
            ("published_t_k_utc", pa.string()),
            ("effective_trade_date", pa.date32()),
            ("lag_days", pa.int32()),
            ("severity", pa.string()),
            ("shock_magnitude", pa.float64()),
            ("is_non_overlap_5td", pa.bool_()),
            ("theater_or_node", pa.string()),
            ("sha256_ref", pa.string()),
            ("description", pa.string()),
        ]
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist(audited, schema=schema)
    pq.write_table(table, output_path, compression="zstd")

    stratum_raw = Counter(r["tk_stratum"] for r in audited)
    stratum_dedup = Counter(r["tk_stratum"] for r in audited if r["is_non_overlap_5td"])
    source_counts = Counter(r["source"] for r in audited)
    return {
        "total_input_rows": len(ps_rows),
        "mapped_rows": len(audited),
        "skipped_unmappable": skipped_unmappable,
        "tk_stratum_raw": dict(sorted(stratum_raw.items())),
        "tk_stratum_non_overlap_5td": dict(sorted(stratum_dedup.items())),
        "source_counts": dict(sorted(source_counts.items())),
    }


def _verify_invariants(graph: LeontiefV6Graph, shocks_path: Path) -> None:
    """Run hard self-checks on graph dimensions, spectral cap, and PortWatch T_k lag."""
    assert len(graph.nodes) >= 150, f"Expected >= 150 nodes, got {len(graph.nodes)}"
    assert len(graph.edges) >= 400, f"Expected >= 400 edges, got {len(graph.edges)}"

    for z_val, a_val in [(0.0, 0.0), (100.0, 2.0), (100.0, 5.0), (-100.0, 5.0)]:
        _, g_eff, rho_eff = compute_effective_matrix(
            graph, z_tightness=z_val, alpha=a_val, gamma=0.65
        )
        assert rho_eff <= MAX_SPECTRAL_RADIUS_CAP + 1e-12, (
            f"Spectral cap violated at z={z_val}, alpha={a_val}: rho_eff={rho_eff}, g_eff={g_eff}"
        )

    # Smoke test propagate_shock & propagate_lead_lag & build_equity_edge_matrix
    dx_hormuz = propagate_shock(graph, "CHOKE_HORMUZ", magnitude=1.0, z_tightness=2.0, alpha=0.5)
    assert dx_hormuz["BNO"] > 0.0, "Hormuz shock must lift Brent (BNO)"
    assert dx_hormuz["FRO"] > 0.0, "Hormuz shock must lift tanker equity (FRO)"
    assert dx_hormuz["DAL"] < 0.0, "Hormuz shock must compress airline (DAL) via jet fuel"

    dx_tw = propagate_shock(graph, "CHOKE_TAIWAN_STRAIT", magnitude=1.0)
    assert dx_tw["TSM"] < 0.0, "Taiwan Strait shock must negatively hit TSM"
    assert dx_tw["NVDA"] < 0.0, "Taiwan Strait shock must negatively hit NVDA"
    assert dx_tw["ITA"] > 0.0, "Taiwan Strait shock must lift defense ETF ITA"

    ll = propagate_lead_lag(graph, {"ASML": 0.05})
    assert ll["TSM"] > 0.0, "ASML positive move must lead TSM positively"
    assert ll["NVDA"] > 0.0, "ASML positive move must propagate multi-hop to NVDA"
    assert ll["ASML"] == 0.0, "Upstream self-echo must be zero in propagate_lead_lag"

    eq_mat = build_equity_edge_matrix(graph, ["ASML", "TSM", "NVDA"])
    assert eq_mat.shape == (3, 3)
    assert eq_mat[1, 0] > 0.0 and eq_mat[2, 1] > 0.0

    # Verify zero PortWatch T_k lookahead in generated Parquet
    tbl = pq.read_table(shocks_path)
    for row in tbl.to_pylist():
        if row["tk_stratum"] == "portwatch_tuesday_tk":
            ev_d: date = row["event_date"]
            eff_d: date = row["effective_trade_date"]
            assert eff_d > ev_d + timedelta(days=1), (
                f"PortWatch T_k violation: {row['event_id']} ev={ev_d} eff={eff_d}"
            )


def main() -> None:
    graph = build_leontief_v6_graph()
    frozen_path = save_leontief_v6(graph, DEFAULT_FROZEN_PATH)
    reloaded = load_leontief_v6(frozen_path)
    shock_stats = build_audited_shocks_parquet(reloaded, output_path=DEFAULT_SHOCKS_OUT_PATH)
    _verify_invariants(reloaded, DEFAULT_SHOCKS_OUT_PATH)

    summary = {
        "frozen_json": str(frozen_path),
        "shocks_parquet": str(DEFAULT_SHOCKS_OUT_PATH),
        "n_nodes": len(reloaded.nodes),
        "n_edges": len(reloaded.edges),
        "node_type_counts": dict(sorted(Counter(n.node_type for n in reloaded.nodes).items())),
        "channel_counts": reloaded.channel_counts,
        "w0_sha256": reloaded.w0_sha256,
        "rho_w0": round(reloaded.rho_w0, 8),
        "rho_lead_lag": round(_spectral_radius(reloaded.W_lead_lag), 8),
        "shock_stats": shock_stats,
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()


__all__ = [
    "ALLOWED_CHANNELS",
    "DEFAULT_FROZEN_PATH",
    "DEFAULT_SHOCKS_OUT_PATH",
    "MAX_SPECTRAL_RADIUS_CAP",
    "EdgeChannel",
    "LeontiefV6Edge",
    "LeontiefV6Graph",
    "LeontiefV6Node",
    "NodeType",
    "build_audited_shocks_parquet",
    "build_equity_edge_matrix",
    "build_leontief_v6_graph",
    "compute_effective_matrix",
    "deduplicate_non_overlapping",
    "load_leontief_v6",
    "propagate_lead_lag",
    "propagate_shock",
    "save_leontief_v6",
]
