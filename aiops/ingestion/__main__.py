"""Entry point: ``python -m aiops.ingest [--selftest] [--json]``.

Offline check (no cluster): ``--selftest`` assembles a frame from a synthetic
Prometheus payload (including a gap) and asserts the Contract-C shape + NaN
policy. The live path prints the frame pulled from Prometheus.

JSON mode: ``--json`` outputs records as JSON array for piping to ingest_watcher.
"""
from __future__ import annotations

import sys

from . import _selftest, fetch


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--help" in argv or "-h" in argv:
        print(__doc__.strip())
        return 0
    if "--selftest" in argv:
        _selftest()
        return 0
    if "--json" in argv:
        # Output JSON for piping to ingest_watcher
        frame = fetch()
        sys.stdout.write(frame.to_json(orient="records") + "\n")
        return 0
    print(fetch().to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
