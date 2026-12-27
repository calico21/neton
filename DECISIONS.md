# Architecture Decision Log (`DECISIONS.md`)

All decisions reflect Turn-1 audit facts (WSL2 Ubuntu 24.04.4 LTS, i7-13620H, 23 GiB RAM visible, RTX 4060 8 GB VRAM, Python 3.12.3, Node v22.22.1, Docker 29.9.2, Compose v5.6.1, `uv` not installed globally).

| ID | Date | Decision | Status | ADR |
| --- | --- | --- | --- | --- |
| ADR-0001 | 2026-12-27 | Append-only bitemporal model (`valid_range tstzrange` + `ingested_at` + `record_kind` assert/supersede/retract) with DB immutability triggers | Accepted | [0001-bitemporal-retraction-semantics.md](docs/adr/0001-bitemporal-retraction-semantics.md) |
| ADR-0002 | 2026-12-27 | Storage boundary: Immutable Bronze (SHA-256 + Zstd), Analytical Silver (`Parquet`/`DuckDB` UTC), Operational Truth (`PostgreSQL 16 + pgvector + btree_gist`), in-memory `rustworkx`/CSR graph | Accepted | [0002-duckdb-postgres-consistency.md](docs/adr/0002-duckdb-postgres-consistency.md) |
| ADR-0003 | 2026-12-27 | AOI-clipped `Sentinel-1` `COG` storage policy & honest physics envelope (no full-scene SLC hoarding; no vehicle tracking claims) | Accepted | [0003-sar-storage-and-physics-policy.md](docs/adr/0003-sar-storage-and-physics-policy.md) |
| ADR-0004 | 2026-12-27 | Lock Python `>=3.12,<3.13` based on verified PyPI `x86_64` wheels and WSL2 host Python 3.12.3 | Accepted | [0004-python-and-host-isolation.md](docs/adr/0004-python-and-host-isolation.md) |
| ADR-0005 | 2026-12-27 | H3 `BIGINT` resolutions `3..7` with mandatory `grid_disk` neighbor joins and `geo_precision` gating (anti-centroid/anti-echo discipline) | Accepted | [0005-h3-spatial-indexing-and-gdelt-noise.md](docs/adr/0005-h3-spatial-indexing-and-gdelt-noise.md) |
| ADR-0006 | 2026-12-27 | `Deck.gl` (`GlobeView`) default 3D UI; `CesiumJS` deferred unless 3D DEM terrain extrusion is required | Accepted | Deferred to Phase 3 |
| ADR-0007 | 2026-12-27 | `GDELT 2.0 Events` uses HTTPS (`lastupdate.txt` lists `http://` links, upgraded to `https://` directly — verified HTTP/2 200 over TLS); `ActionGeo_Type` verified live (`1=country`, `2/5=admin1`, `3/4=admin2`, `0=unknown`); `event_entity_links` added in `0003` instead of overloading `event_links` | Accepted | [0006-link-endpoint-revision-semantics.md](docs/adr/0006-link-endpoint-revision-semantics.md) |

## Host Collision Finding (Turn-1 Audit)
During Turn-1 audit, an unrelated Docker Compose stack named `neton` (working dir `/home/alexr/neton`, lowercase) was detected running `/neton-postgres-1` on `127.0.0.1:5433`, and `ouroboros_db` was bound to `0.0.0.0:5432`. To guarantee zero interference:
- This repository sets `name: neton-geo` in `docker-compose.yml`.
- Postgres container is named `neton-geo-postgres` with isolated volume `neton_geo_pgdata`.
- Default host port is `127.0.0.1:5434` (configurable via `POSTGRES_PORT`).
