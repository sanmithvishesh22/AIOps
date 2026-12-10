"""Initialize the persistent schemas and apply checked-in inference migrations."""
from __future__ import annotations

from pathlib import Path

from .core import store


PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXPERIMENT_SCHEMA = PROJECT_ROOT / "experiment" / "schema.sql"
INFERENCE_MIGRATION = PROJECT_ROOT / "migrations" / "001_inference_unique_constraint.sql"


def initialize() -> None:
    """Apply idempotent schema initialization and versioned migrations."""
    store.init()
    for path in (EXPERIMENT_SCHEMA, INFERENCE_MIGRATION):
        sql = path.read_text(encoding="utf-8")
        with store._connect() as conn, conn.cursor() as cur:
            cur.execute(sql)


def main() -> int:
    initialize()
    print("Database bootstrap complete: inference, experiment schema, migration 001")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
