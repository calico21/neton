"""Registry-driven health & baseline audit for core, gate, optional, and planned domains."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import psycopg

from pipeline.signals.connectors._common import DEFAULT_SILVER_DIR, as_utc, parquet_glob
from pipeline.signals.connectors.air import fetch_faa_kicz_advisories
from pipeline.signals.connectors.energy_thermal import has_firms_key
from pipeline.signals.connectors.sar import has_cdse_oauth
from pipeline.signals.contract import ConnectorSpec, ConnectorStatus, DomainId
from pipeline.signals.registry import (
    CONNECTOR_REGISTRY,
    DOMAIN_BY_ID,
    DOMAIN_REGISTRY,
    list_connectors_for_domain,
)


def _audit_silver_spec(
    dcon: duckdb.DuckDBPyConnection,
    spec: ConnectorSpec,
    silver_dir: Path,
    now_utc: datetime,
) -> dict[str, Any]:
    ds = spec.silver_dataset or spec.connector_id
    glob_p = parquet_glob(silver_dir, ds)
    dspec = DOMAIN_BY_ID[spec.domain]
    if not glob_p:
        return {
            "connector": spec.connector_id,
            "domain": spec.domain.value,
            "role": spec.role.value,
            "cadence": spec.cadence.value,
            "ui_badge": spec.ui_badge,
            "is_optional": spec.is_optional,
            "family": dspec.domain.value,
            "label": spec.data_source,
            "status": ConnectorStatus.DEGRADED.value,
            "rows": 0,
            "baseline_days": 0.0,
            "latest_utc": None,
        }
    try:
        row = dcon.execute(
            f"""
            SELECT COUNT(*), MIN(event_time), MAX(event_time)
            FROM read_parquet('{glob_p}', union_by_name=true)
            """
        ).fetchone()
        cnt = int(row[0]) if row else 0
        min_t = row[1] if row else None
        max_t = row[2] if row else None
        b_days = 0.0
        if min_t is not None and max_t is not None:
            t1 = as_utc(min_t)
            t2 = as_utc(max_t)
            b_days = round(max(0.0, (t2 - t1).total_seconds() / 86400.0), 2)
            stale_h = (now_utc - t2).total_seconds() / 3600.0
        else:
            stale_h = 999.0
        if stale_h > 48.0:
            status = ConnectorStatus.DEGRADED.value
        elif b_days < spec.min_baseline_days:
            status = ConnectorStatus.WARMUP.value
        else:
            status = ConnectorStatus.LIVE.value
        return {
            "connector": spec.connector_id,
            "domain": spec.domain.value,
            "role": spec.role.value,
            "cadence": spec.cadence.value,
            "ui_badge": spec.ui_badge,
            "is_optional": spec.is_optional,
            "family": dspec.domain.value,
            "label": spec.data_source,
            "status": status,
            "rows": cnt,
            "baseline_days": b_days,
            "latest_utc": as_utc(max_t).isoformat() if max_t else None,
        }
    except Exception as exc:
        return {
            "connector": spec.connector_id,
            "domain": spec.domain.value,
            "role": spec.role.value,
            "cadence": spec.cadence.value,
            "ui_badge": spec.ui_badge,
            "is_optional": spec.is_optional,
            "family": dspec.domain.value,
            "label": spec.data_source,
            "status": f"ERROR:{type(exc).__name__}",
            "rows": 0,
            "baseline_days": 0.0,
            "latest_utc": None,
        }


def audit_connector_health(
    conn: psycopg.Connection[Any],
    *,
    silver_dir: Path = DEFAULT_SILVER_DIR,
) -> list[dict[str, Any]]:
    """Audit live status, row counts, and baseline depth for every registered connector."""
    now_utc = datetime.now(UTC)
    dcon = duckdb.connect()
    results: list[dict[str, Any]] = []
    try:
        for spec in CONNECTOR_REGISTRY:
            if spec.silver_dataset:
                results.append(_audit_silver_spec(dcon, spec, silver_dir, now_utc))
            elif spec.connector_id == "faa_kicz":
                kicz = fetch_faa_kicz_advisories()
                results.append(
                    {
                        "connector": spec.connector_id,
                        "domain": spec.domain.value,
                        "role": spec.role.value,
                        "cadence": spec.cadence.value,
                        "ui_badge": spec.ui_badge,
                        "is_optional": spec.is_optional,
                        "family": spec.domain.value,
                        "label": spec.data_source,
                        "status": (
                            ConnectorStatus.LIVE.value
                            if kicz.get("status") == "OK"
                            else ConnectorStatus.DEGRADED.value
                        ),
                        "rows": len(kicz.get("fir_mentions") or []),
                        "baseline_days": 0.0,
                        "latest_utc": kicz.get("fetched_at"),
                    }
                )
            elif spec.connector_id == "cdse_sentinel1":
                ready = has_cdse_oauth()
                results.append(
                    {
                        "connector": spec.connector_id,
                        "domain": spec.domain.value,
                        "role": spec.role.value,
                        "cadence": spec.cadence.value,
                        "ui_badge": spec.ui_badge,
                        "is_optional": True,
                        "family": spec.domain.value,
                        "label": spec.data_source,
                        "status": (
                            ConnectorStatus.LIVE.value
                            if ready
                            else ConnectorStatus.AUTH_MISSING.value
                        ),
                        "rows": 0,
                        "baseline_days": 0.0,
                        "latest_utc": None,
                    }
                )
            elif spec.connector_id == "nasa_firms":
                ready = has_firms_key()
                results.append(
                    {
                        "connector": spec.connector_id,
                        "domain": spec.domain.value,
                        "role": spec.role.value,
                        "cadence": spec.cadence.value,
                        "ui_badge": spec.ui_badge,
                        "is_optional": True,
                        "family": spec.domain.value,
                        "label": spec.data_source,
                        "status": (
                            ConnectorStatus.LIVE.value
                            if ready
                            else ConnectorStatus.AUTH_MISSING.value
                        ),
                        "rows": 0,
                        "baseline_days": 0.0,
                        "latest_utc": None,
                    }
                )
            elif not spec.enabled:
                results.append(
                    {
                        "connector": spec.connector_id,
                        "domain": spec.domain.value,
                        "role": spec.role.value,
                        "cadence": spec.cadence.value,
                        "ui_badge": spec.ui_badge,
                        "is_optional": True,
                        "family": spec.domain.value,
                        "label": spec.data_source,
                        "status": ConnectorStatus.OPTIONAL_DISABLED.value,
                        "rows": 0,
                        "baseline_days": 0.0,
                        "latest_utc": None,
                    }
                )
            elif spec.connector_id in (
                "marad_msci",
                "ripestat_bgp",
                "ripe_atlas",
                "usgs_fdsn",
                "celestrak_gp",
                "wikimedia_revisions",
                "metar_sigmet_wx",
            ):
                results.append(
                    {
                        "connector": spec.connector_id,
                        "domain": spec.domain.value,
                        "role": spec.role.value,
                        "cadence": spec.cadence.value,
                        "ui_badge": spec.ui_badge,
                        "is_optional": spec.is_optional,
                        "family": spec.domain.value,
                        "label": spec.data_source,
                        "status": ConnectorStatus.LIVE.value,
                        "rows": 0,
                        "baseline_days": 0.0,
                        "latest_utc": now_utc.isoformat(),
                    }
                )
            elif spec.connector_id in ("easa_czib", "ofac_sdn", "gdelt"):
                rows_cnt = 0
                latest_iso: str | None = None
                try:
                    with conn.cursor() as cur:
                        if spec.connector_id == "easa_czib":
                            cur.execute(
                                "SELECT COUNT(*), MAX(ingested_at) FROM feed_items "
                                "WHERE logical_key LIKE 'easa:czib%%'"
                            )
                        elif spec.connector_id == "ofac_sdn":
                            cur.execute(
                                "SELECT COUNT(*), MAX(ingested_at) FROM fusion_alerts "
                                "WHERE alert_type = 'sanctioned_or_dark_vessel' "
                                "AND suppressed_reason IS NULL"
                            )
                        else:
                            cur.execute(
                                "SELECT COUNT(*), MAX(ingested_at) FROM events "
                                "WHERE source_id = 'gdelt_events' "
                                "AND ingested_at >= NOW() - INTERVAL '72 hours'"
                            )
                        r = cur.fetchone()
                        if r:
                            rows_cnt = int(r[0] or 0)
                            latest_iso = as_utc(r[1]).isoformat() if r[1] else None
                except Exception:
                    pass
                results.append(
                    {
                        "connector": spec.connector_id,
                        "domain": spec.domain.value,
                        "role": spec.role.value,
                        "cadence": spec.cadence.value,
                        "ui_badge": spec.ui_badge,
                        "is_optional": spec.is_optional,
                        "family": spec.domain.value,
                        "label": spec.data_source,
                        "status": (
                            ConnectorStatus.LIVE.value
                            if rows_cnt > 0
                            else ConnectorStatus.WARMUP.value
                        ),
                        "rows": rows_cnt,
                        "baseline_days": 0.0,
                        "latest_utc": latest_iso,
                    }
                )
    finally:
        dcon.close()
    return results


def build_sources_domain_payload(
    conn: psycopg.Connection[Any],
    *,
    silver_dir: Path = DEFAULT_SILVER_DIR,
) -> dict[str, Any]:
    """Build grouped registry payload for `GET /api/sources` (backwards-compatible)."""
    flat = audit_connector_health(conn, silver_dir=silver_dir)
    by_id = {c["connector"]: c for c in flat}

    core_health = [
        c
        for c in flat
        if not c.get("is_optional")
        and c.get("domain")
        not in (DomainId.CONTEXT.value, DomainId.ENVIRONMENTAL_GATE.value)
    ]
    context_connectors = [c for c in flat if c.get("domain") == DomainId.CONTEXT.value]
    gates = [c for c in flat if c.get("domain") == DomainId.ENVIRONMENTAL_GATE.value]
    optional_connectors = [c for c in flat if c.get("is_optional")]

    domains_grouped: list[dict[str, Any]] = []
    planned_domains: list[dict[str, Any]] = []
    for dspec in DOMAIN_REGISTRY:
        cs = [
            by_id[s.connector_id]
            for s in list_connectors_for_domain(dspec.domain)
            if s.connector_id in by_id
        ]
        item = {
            "domain": dspec.domain.value,
            "display_name": dspec.display_name,
            "badge": dspec.badge,
            "category": dspec.category,
            "max_votes": dspec.max_votes,
            "can_trigger_high_alert": dspec.can_trigger_high_alert,
            "enabled": dspec.enabled,
            "description": dspec.description,
            "planned_sources": list(dspec.planned_sources),
            "status": (
                ConnectorStatus.NOT_CONFIGURED.value
                if not dspec.enabled
                else (
                    ConnectorStatus.LIVE.value
                    if any(c["status"] == ConnectorStatus.LIVE.value for c in cs)
                    else (cs[0]["status"] if cs else ConnectorStatus.WARMUP.value)
                )
            ),
            "connectors": cs,
        }
        if dspec.category == "planned":
            planned_domains.append(item)
        else:
            domains_grouped.append(item)

    return {
        "connector_health": flat,
        "domains": domains_grouped,
        "core_health": core_health,
        "context_connectors": context_connectors,
        "gates": gates,
        "optional_connectors": optional_connectors,
        "planned_domains": planned_domains,
    }
