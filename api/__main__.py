"""Uvicorn launcher bound strictly to localhost (127.0.0.1)."""

from __future__ import annotations

import os

import uvicorn


def main() -> None:
    port = int(os.environ.get("API_PORT", "8000"))
    uvicorn.run("api.app:app", host="127.0.0.1", port=port, reload=False)


if __name__ == "__main__":
    main()
