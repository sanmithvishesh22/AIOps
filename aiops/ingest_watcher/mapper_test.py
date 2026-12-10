"""Unit tests for ingest_watcher/mapper.py.

Run with: python -m aiops.ingest_watcher.mapper_test --selftest
"""
from __future__ import annotations

import math
import sys
import unittest

from . import mapper


class TestIngestionRecord(unittest.TestCase):
    """Tests for IngestionRecord validation."""

    def test_valid_record_from_dict(self):
        """One valid record is parsed correctly."""
        data = {
            "ts": 1000.0,
            "service": "orders",
            "p95_ms": 42.5,
            "error_rate": 0.015,
            "cpu": 0.67,
            "mem": 0.45,
            "replicas": 2,
            "rps": 84.0,
        }
        rec = mapper.IngestionRecord.from_dict(data)
        self.assertEqual(rec.ts, 1000.0)
        self.assertEqual(rec.service, "orders")
        self.assertEqual(rec.p95_ms, 42.5)
        self.assertEqual(rec.error_rate, 0.015)
        self.assertEqual(rec.cpu, 0.67)
        self.assertEqual(rec.mem, 0.45)
        self.assertEqual(rec.replicas, 2.0)
        self.assertEqual(rec.rps, 84.0)

    def test_missing_ts_raises_keyerror(self):
        """Missing 'ts' field raises KeyError."""
        with self.assertRaises(KeyError) as ctx:
            mapper.IngestionRecord.from_dict({"service": "orders"})
        self.assertEqual(ctx.exception.args[0], "ts")

    def test_missing_service_raises_keyerror(self):
        """Missing 'service' field raises KeyError."""
        with self.assertRaises(KeyError) as ctx:
            mapper.IngestionRecord.from_dict({"ts": 1000.0})
        self.assertEqual(ctx.exception.args[0], "service")

    def test_nan_metric_becomes_none(self):
        """NaN metric value becomes None (skipped)."""
        data = {
            "ts": 1000.0,
            "service": "orders",
            "p95_ms": float("nan"),
        }
        rec = mapper.IngestionRecord.from_dict(data)
        self.assertIsNone(rec.p95_ms)

    def test_json_numbers_only_and_real_zero_is_preserved(self):
        rec = mapper.IngestionRecord.from_dict({
            "ts": 1000,
            "service": "orders",
            "p95_ms": "12.5",
            "error_rate": True,
            "cpu": 0,
        })
        self.assertIsNone(rec.p95_ms)
        self.assertIsNone(rec.error_rate)
        self.assertEqual(rec.cpu, 0.0)
        with self.assertRaisesRegex(ValueError, "Unix timestamp"):
            mapper.IngestionRecord.from_dict({"ts": "1000", "service": "orders"})


class TestMapRecord(unittest.TestCase):
    """Tests for map_record() function."""

    def test_one_record_produces_six_rows(self):
        """One valid record produces exactly 6 metric rows."""
        rec = mapper.IngestionRecord(
            ts=1000.0,
            service="orders",
            p95_ms=42.5,
            error_rate=0.015,
            cpu=0.67,
            mem=0.45,
            replicas=2.0,
            rps=84.0,
        )
        rows = mapper.map_record(rec)
        self.assertEqual(len(rows), 6)

    def test_rows_have_correct_structure(self):
        """Each row has correct ts, module, service, kind, value, meta."""
        rec = mapper.IngestionRecord(
            ts=1000.0,
            service="orders",
            p95_ms=42.5,
            error_rate=0.015,
            cpu=0.67,
            mem=0.45,
            replicas=2.0,
            rps=84.0,
        )
        rows = mapper.map_record(rec)

        kinds = {r["kind"] for r in rows}
        self.assertEqual(kinds, {"p95_ms", "error_rate", "cpu", "mem", "replicas", "rps"})

        for row in rows:
            self.assertEqual(row["ts"], 1000.0)
            self.assertEqual(row["module"], "ingest")
            self.assertEqual(row["service"], "orders")
            self.assertEqual(row["meta"], None)

    def test_nan_metric_skipped(self):
        """NaN metric value does not produce a row."""
        rec = mapper.IngestionRecord(
            ts=1000.0,
            service="orders",
            p95_ms=42.5,
            error_rate=float("nan"),  # Should be skipped
            cpu=0.67,
            mem=0.45,
            replicas=2.0,
            rps=84.0,
        )
        rows = mapper.map_record(rec)
        self.assertEqual(len(rows), 5)
        kinds = {r["kind"] for r in rows}
        self.assertNotIn("error_rate", kinds)

    def test_inf_metric_skipped(self):
        """Infinity metric value does not produce a row."""
        rec = mapper.IngestionRecord(
            ts=1000.0,
            service="orders",
            p95_ms=float("inf"),  # Should be skipped
            error_rate=0.015,
            cpu=0.67,
            mem=0.45,
            replicas=2.0,
            rps=84.0,
        )
        rows = mapper.map_record(rec)
        self.assertEqual(len(rows), 5)
        kinds = {r["kind"] for r in rows}
        self.assertNotIn("p95_ms", kinds)

    def test_none_metric_skipped(self):
        """None metric value does not produce a row."""
        rec = mapper.IngestionRecord(
            ts=1000.0,
            service="orders",
            p95_ms=42.5,
            error_rate=None,  # Should be skipped
            cpu=0.67,
            mem=0.45,
            replicas=2.0,
            rps=84.0,
        )
        rows = mapper.map_record(rec)
        self.assertEqual(len(rows), 5)
        kinds = {r["kind"] for r in rows}
        self.assertNotIn("error_rate", kinds)


class TestMapJsonRecords(unittest.TestCase):
    """Tests for map_json_records() function."""

    def test_empty_input(self):
        """Empty input produces empty output."""
        rows, total, skipped, produced = mapper.map_json_records([])
        self.assertEqual(len(rows), 0)
        self.assertEqual(total, 0)
        self.assertEqual(skipped, 0)
        self.assertEqual(produced, 0)

    def test_single_record_metrics_counted(self):
        """All 6 metrics counted even when some are NaN."""
        records = [{
            "ts": 1000.0,
            "service": "orders",
            "p95_ms": None,
            "error_rate": None,
            "cpu": None,
            "mem": None,
            "replicas": None,
            "rps": None,
        }]
        rows, total, skipped, produced = mapper.map_json_records(records)
        self.assertEqual(total, 6)
        self.assertEqual(skipped, 6)
        self.assertEqual(produced, 0)
        self.assertEqual(len(rows), 0)

    def test_multiple_records_separate_rows(self):
        """Records with different services produce separate rows."""
        records = [
            {
                "ts": 1000.0,
                "service": "orders",
                "p95_ms": 42.5,
                "error_rate": 0.01,
                "cpu": 0.5,
                "mem": 0.3,
                "replicas": 2,
                "rps": 84.0,
            },
            {
                "ts": 1000.0,
                "service": "catalogue",
                "p95_ms": 10.0,
                "error_rate": 0.005,
                "cpu": 0.3,
                "mem": 0.2,
                "replicas": 2,
                "rps": 50.0,
            },
        ]
        rows, total, skipped, produced = mapper.map_json_records(records)
        self.assertEqual(produced, 12)  # 6 metrics × 2 services
        self.assertEqual(len(rows), 12)

        orders_rows = [r for r in rows if r["service"] == "orders"]
        catalogue_rows = [r for r in rows if r["service"] == "catalogue"]
        self.assertEqual(len(orders_rows), 6)
        self.assertEqual(len(catalogue_rows), 6)

    def test_timestamps_preserved(self):
        """Unix timestamps are preserved as floats."""
        records = [{
            "ts": 1767050101.25,
            "service": "orders",
            "p95_ms": 42.5,
            "error_rate": 0.01,
            "cpu": 0.5,
            "mem": 0.3,
            "replicas": 2,
            "rps": 84.0,
        }]
        rows, _, _, _ = mapper.map_json_records(records)
        for row in rows:
            self.assertEqual(row["ts"], 1767050101.25)


class TestStoreCompatibility(unittest.TestCase):
    """Tests for compatibility with store.normalize()."""

    def test_output_compatible_with_store_normalize(self):
        """Mapper output is directly usable with store.normalize()."""
        from aiops import core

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
        rows, _, _, _ = mapper.map_json_records(records)

        # This should not raise
        tuples = core.store.normalize(rows)

        self.assertEqual(len(tuples), 6)
        # Check tuple structure: (ts, module, service, kind, value, meta)
        for t in tuples:
            self.assertEqual(len(t), 6)


def selftest():
    """Run offline selftest."""
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()

    suite.addTests(loader.loadTestsFromTestCase(TestIngestionRecord))
    suite.addTests(loader.loadTestsFromTestCase(TestMapRecord))
    suite.addTests(loader.loadTestsFromTestCase(TestMapJsonRecords))
    suite.addTests(loader.loadTestsFromTestCase(TestStoreCompatibility))

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)

    if result.wasSuccessful():
        print("\nmapper_test selftest OK")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    else:
        unittest.main()
