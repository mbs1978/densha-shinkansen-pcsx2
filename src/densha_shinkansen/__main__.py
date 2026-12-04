"""Allow running `python3 -m densha_shinkansen`."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
