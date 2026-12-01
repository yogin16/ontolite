"""Allow invoking the OntoLite CLI via `python -m ontolite`."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
