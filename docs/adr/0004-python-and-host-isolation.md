# ADR-0004: Python Version Pinning & Host Isolation

## Status
Accepted (2026-12-27)

## Context
Turn-1 audit verified the exact WSL2 environment:
- Ubuntu 24.04.4 LTS (`x86_64`), i7-13620H, 23 GiB RAM visible, RTX 4060 Laptop GPU (8188 MiB VRAM).
- Installed Linux Python: `3.12.3` (`/usr/bin/python3.12`) and `3.10`. **No Python 3.13 is installed in WSL2.**
- `uv` is not installed globally on the host.
- Node `v22.22.1`, npm `10.9.4`, `pnpm` missing.
- Docker `29.9.2`, Compose `v5.6.1`, cached `pgvector/pgvector:pg16` (`PG_VERSION=16.16-1.pgdg13+1`).
- **Collision hazard:** Unrelated stack `/home/alexr/neton` runs container `/neton-postgres-1` on `127.0.0.1:5433`; `ouroboros_db` binds `0.0.0.0:5432`.

## Decision
1. **Pin `requires-python = ">=3.12,<3.13"`** in `pyproject.toml`. Live PyPI JSON checks (2026-12-27) confirmed Linux `x86_64` wheels on CPython 3.12 for all required Phase 0–4 packages (`pydantic 2.14.4`, `pydantic-settings 2.16.4`, `zstandard 0.26.0`, `psycopg 3.3.11`, `duckdb 2.0.1`, `h3 4.5.1`, `pyyaml 6.0.5`, `pyarrow 27.0.0`, `scipy 1.18.1`, `rustworkx 0.18.1`, `lightgbm 4.7.0`, `torch 2.16.0`, `rasterio 1.5.2`, `pytest 9.2.0`, `ruff 0.17.8`, `mypy 2.5.0`). Both `scipy 1.18.1` and `rasterio 1.5.2` require `>=3.12`.
2. **Isolate venv:** Create `.venv/` locally inside `/home/alexr/Neton` using `/usr/bin/python3.12 -m venv .venv`; never touch `/home/alexr/project_gp_env`. Keep `pyproject.toml` fully `uv`-compatible once the user installs `uv`.
3. **Isolate Docker stack:** Compose project name `neton-geo`, container `neton-geo-postgres`, volume `neton_geo_pgdata`, default port `127.0.0.1:5434`. Never touch port `5432` or `5433`.
4. **Defer heavy optional deps:** Put `scipy`, `rustworkx`, `lightgbm`, `rasterio`, and `torch` in optional extras so Phase 0 stays compact and fast.
