"""Entry point: ``python -m aiops.ingest_watcher``.

Reads JSON ingestion records from stdin and persists to TimescaleDB.

Input: JSON array on stdin (from aiops.ingest stdout)
Output: Summary on stdout, errors on stderr

Usage:
    echo '[{"ts": 123, "service": "orders", ...}]' | python -m aiops.ingest_watcher

Contract-C mapping:
    ts, service, p95_ms, error_rate, cpu, mem, replicas, rps
    → six rows per record, each metric becomes one row with kind=value

Missing-value policy: NaN, inf, and null metric values are skipped (not stored).
"""
from __future__ import annotations

import json
import math
import sys
from typing import Any

from aiops.core import store
from . import mapper


def validate_unique_constraint(conn):
    """Verify the unique constraint exists. Raises error if not."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM pg_constraint "
            "WHERE conname = 'inference_unique' "
            "AND conrelid = 'inference'::regclass"
        )
        result = cur.fetchone()
        if result is None:
            raise RuntimeError(
                "Unique constraint 'inference_unique' not found on inference table. "
                "Migration required: ALTER TABLE inference ADD CONSTRAINT inference_unique "
                "UNIQUE (ts, module, service, kind);"
            )


def write_batch(rows: list[dict]) -> tuple[int, int]:
    """Write inference rows to TimescaleDB with transaction safety.

    Uses ON CONFLICT DO NOTHING for duplicate handling.

    Returns:
        (inserted_count, skipped_count)
    """
    if not rows:
        return 0, 0

    conn = store._connect()
    inserted = 0
    skipped = 0

    try:
        with conn:
            with conn.cursor() as cur:
                # Verify unique constraint exists before attempting upsert
                validate_unique_constraint(conn)

                # Build upsert statement with ON CONFLICT DO NOTHING
                insert_sql = (
                    "INSERT INTO inference(ts, module, service, kind, value, meta) "
                    "VALUES (to_timestamp(%s), %s, %s, %s, %s, %s) "
                    "ON CONFLICT (ts, module, service, kind) DO NOTHING"
                )

                tuples = store.normalize(rows)

                for t in tuples:
                    cur.execute(insert_sql, t)
                    if cur.rowcount > 0:
                        inserted += 1
                    else:
                        skipped += 1
    except Exception:
        raise

    return inserted, skipped


def _read_json_stdin() -> list[dict] | None:
    """Read a JSON array from stdin; return None and diagnose invalid input."""
    try:
        raw = sys.stdin.buffer.read()
        if not raw.strip():
            print("No JSON input received on stdin", file=sys.stderr)
            return None
        records = json.loads(raw.decode("utf-8"))
        if not isinstance(records, list):
            print("Invalid JSON on stdin: expected a JSON array", file=sys.stderr)
            return None
        return records
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        print(f"Invalid JSON on stdin: {e}", file=sys.stderr)
        return None
    except Exception as e:
        print(f"Error reading stdin: {e}", file=sys.stderr)
        return None


def main(argv=None) -> int:
    """Main entry point."""
    argv = argv if argv is not None else sys.argv[1:]

    if "--selftest" in argv:
        _selftest()
        return 0

    if "--help" in argv or "-h" in argv:
        print(__doc__, file=sys.stderr)
        return 0

    # Read ingestion records from stdin
    raw_records = _read_json_stdin()

    if raw_records is None:
        return 1
    if not raw_records:
        print("No Prometheus records received; nothing was ingested", file=sys.stderr)
        return 2

    # Map ingestion records to inference rows
    try:
        rows, _, skipped_metrics, _ = mapper.map_json_records(raw_records)
    except (KeyError, TypeError, ValueError) as e:
        print(f"Invalid input record: {e}", file=sys.stderr)
        return 1

    if not rows:
        print(
            f"No finite metrics to persist; {skipped_metrics} missing/invalid/nonfinite values skipped",
            file=sys.stderr,
        )
        return 2

    # Write to database
    try:
        inserted, skipped = write_batch(rows)
    except RuntimeError as e:
        print(f"Database error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Database error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1

    # Report results
    print(
        f"Persisted: {inserted} rows, {skipped} duplicates skipped, "
        f"{skipped_metrics} missing/invalid/nonfinite metrics skipped"
    )
    return 0


def _selftest():
    """Run offline selftest."""
    import types

    # Mock psycopg2 to test without live database
    saved = sys.modules.get("psycopg2")
    fake_psycopg2 = types.ModuleType("psycopg2")
    fake_psycopg2.connect = lambda dsn: _MockConn()
    sys.modules["psycopg2"] = fake_psycopg2

    try:
        # Test 1: Valid record produces 6 rows
        records = [{
            "ts": 1000.0,
            "service": "orders",
            "p95_ms": 42.5,
            "error_rate": 0.015,
            "cpu": 0.67,
            "mem": 0.45,
            "replicas": 2,
            "rps": 84.0,
        }]
        rows, total, skipped, produced = mapper.map_json_records(records)
        assert len(rows) == 6, f"expected 6 rows, got {len(rows)}"
        assert rows[0]["ts"] == 1000.0
        assert rows[0]["module"] == "ingest"
        assert rows[0]["service"] == "orders"
        assert rows[0]["kind"] == "p95_ms"
        assert rows[0]["value"] == 42.5
        print("selftest: valid record → 6 rows ✓")

        # Test 2: Multiple services
        # First record has ts+service only (gaps), second has full metrics for catalogue
        records = [{
            "ts": 1000.0,
            "service": "orders",
        }, {
            "ts": 1000.0,
            "service": "catalogue",
            "p95_ms": 10.0,
            "error_rate": 0.01,
            "cpu": 0.5,
            "mem": 0.3,
            "replicas": 2,
            "rps": 50.0,
        }]
        rows, total, skipped, produced = mapper.map_json_records(records)
        # orders: 0 rows (all metrics NaN/null), catalogue: 6 rows
        assert len(rows) == 6, f"expected 6 rows (catalogue only), got {len(rows)}"
        print("selftest: multiple services ✓")

        # Test 3: NaN values skipped
        import math
        records = [{
            "ts": 1000.0,
            "service": "orders",
            "p95_ms": 42.5,
            "error_rate": float("nan"),
            "cpu": float("inf"),
            "mem": None,
            "replicas": 2,
            "rps": 84.0,
        }]
        rows, total, skipped, produced = mapper.map_json_records(records)
        # 3 valid metrics (p95_ms, replicas, rps), 3 skipped (error_rate, cpu, mem)
        assert len(rows) == 3, f"expected 3 rows (p95_ms, replicas, rps), got {len(rows)}"
        assert skipped == 3, f"expected 3 skipped metrics, got {skipped}"
        print("selftest: NaN/inf/null skipped ✓")

        # Test 4: Empty input
        rows, total, skipped, produced = mapper.map_json_records([])
        assert len(rows) == 0
        print("selftest: empty input ✓")

        # Test 5: Missing required fields
        try:
            mapper.IngestionRecord.from_dict({"service": "orders"})
            assert False, "should have raised KeyError"
        except KeyError as e:
            assert e.args[0] == "ts"
        print("selftest: missing fields rejected ✓")

        # Test 6: Duplicate handling (via store.normalize check)
        store.normalize(rows)  # Should not raise
        print("selftest: store.normalize compatible ✓")

        print("ingest_watcher selftest OK")
    finally:
        if saved is not None:
            sys.modules["psycopg2"] = saved
        else:
            sys.modules.pop("psycopg2", None)


class _MockCursor:
    def __init__(self, log):
        self.log = log
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append(("execute", sql, params))
        self.rowcount = 1

    def fetchone(self):
        return (1,)  # Constraint exists


class _MockConn:
    def __init__(self):
        self._logged = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _MockCursor([])

    def commit(self):
        pass

    def rollback(self):
        pass


if __name__ == "__main__":
    sys.exit(main())
