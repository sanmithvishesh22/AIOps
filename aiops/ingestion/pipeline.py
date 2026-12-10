"""Run ingestion and persistence as a failure-propagating pipeline."""
from __future__ import annotations

import subprocess
import sys


def main() -> int:
    ingestion = subprocess.Popen(
        [sys.executable, "-m", "aiops.ingestion", "--json"],
        stdout=subprocess.PIPE,
    )
    assert ingestion.stdout is not None
    watcher = subprocess.Popen(
        [sys.executable, "-m", "aiops.ingest_watcher"],
        stdin=ingestion.stdout,
    )
    ingestion.stdout.close()
    watcher_status = watcher.wait()
    ingestion_status = ingestion.wait()
    return ingestion_status or watcher_status


if __name__ == "__main__":
    raise SystemExit(main())
