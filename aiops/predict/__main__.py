"""Compatibility command delegating to :mod:`aiops.prediction`."""
from aiops.prediction.__main__ import main


if __name__ == "__main__":
    raise SystemExit(main())
