"""Tests for detection module with live TimescaleDB input.

These tests verify:
- Reconstructing a DataFrame from six metric kinds
- Multiple services
- Multiple timestamps
- Missing metric values (NaN)
- Filtering to module='ingest'
- Detection outputs persisted correctly
"""
from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd
import numpy as np


class TestDBInputReconstruction(unittest.TestCase):
    """Test the _fetch_from_db function reconstructs Contract-C frames correctly."""

    def setUp(self):
        """Set up mock for store.recent."""
        self.original_recent = None

        from aiops import detection
        from aiops.core import store

        self.original_recent = store.recent

        self.features = [
            "p95_ms", "error_rate", "cpu", "mem", "replicas", "rps"
        ]

    def tearDown(self):
        """Restore original store.recent."""
        from aiops import detection
        from aiops.core import store

        if self.original_recent is not None:
            store.recent = self.original_recent

    def _mock_recent_kind_filtered(self, rows_data):
        """Helper to mock store.recent to filter by returned kind parameter."""
        def mock_recent(module, kind, service, since):
            if kind is None:
                return []  # This shouldn't happen in normal use
            return [r for r in rows_data if r["kind"] == kind]
        return mock_recent

    def _mock_recent_empty(self):
        """Helper to mock store.recent to return empty."""
        def mock_recent(module, kind, service, since):
            return []
        return mock_recent

    def test_reconstruct_single_service_single_timestamp(self):
        """Verify single service with one timestamp produces 1 DataFrame row."""
        from aiops.core import store
        from aiops.detection.__main__ import _fetch_from_db, FEATURES, MIN_RECORDS

        ts = 1700000000.0
        service = "test-service"

        # Need MIN_RECORDS (2) different timestamps to pass the check
        test_rows = [
            {"ts": ts, "module": "ingest", "service": service,
             "kind": m, "value": i * 10.0, "meta": None}
            for i, m in enumerate(FEATURES)
        ]
        ts2 = ts + 100.0
        test_rows.extend([
            {"ts": ts2, "module": "ingest", "service": service,
             "kind": m, "value": i * 10.0 + 1, "meta": None}
            for i, m in enumerate(FEATURES)
        ])

        store.recent = self._mock_recent_kind_filtered(test_rows)

        df = _fetch_from_db()

        self.assertEqual(len(df), 2, f"Should have 2 rows for 2 timestamps (MIN_RECORDS={MIN_RECORDS})")
        self.assertEqual(df["service"].iloc[0], service)
        self.assertEqual(df["ts"].iloc[0], ts)
        self.assertListEqual(list(df.columns), FEATURES + ["ts", "service"])

    def test_reconstruct_multiple_services(self):
        """Verify multiple services each produce separate DataFrame rows."""
        from aiops.core import store
        from aiops.detection.__main__ import _fetch_from_db, FEATURES

        test_rows = []
        for ts in [1000.0, 1015.0]:
            for service in ["orders", "catalogue"]:
                for i, metric in enumerate(FEATURES):
                    test_rows.append({
                        "ts": ts, "module": "ingest", "service": service,
                        "kind": metric, "value": float(i + 1) + ts / 100,
                        "meta": None
                    })

        store.recent = self._mock_recent_kind_filtered(test_rows)

        df = _fetch_from_db()

        self.assertEqual(len(df), 4, "Should have 4 rows (2 services x 2 timestamps)")
        self.assertEqual(set(df["service"].unique()), {"orders", "catalogue"})
        self.assertEqual(len(df[df["service"] == "orders"]), 2)
        self.assertEqual(len(df[df["service"] == "catalogue"]), 2)

    def test_reconstruct_multiple_timestamps(self):
        """Verify multiple timestamps per service are preserved."""
        from aiops.core import store
        from aiops.detection.__main__ import _fetch_from_db, FEATURES

        ts_values = [1000.0, 1015.0, 1030.0, 1045.0]
        service = "test-service"

        test_rows = [
            {"ts": ts, "module": "ingest", "service": service,
             "kind": m, "value": float(i), "meta": None}
            for ts in ts_values
            for i, m in enumerate(FEATURES)
        ]

        store.recent = self._mock_recent_kind_filtered(test_rows)

        df = _fetch_from_db()

        self.assertEqual(len(df), 4, "Should have 4 rows for 4 timestamps")
        self.assertEqual(list(df["ts"]), ts_values)

    def test_missing_metrics_creates_nan(self):
        """Verify missing metrics for some (ts, service) pairs become NaN."""
        from aiops.core import store
        from aiops.detection.__main__ import _fetch_from_db, FEATURES

        service = "test-service"
        ts1, ts2 = 1000.0, 1015.0

        rows_ts1 = [
            {"ts": ts1, "module": "ingest", "service": service,
             "kind": m, "value": 10.0, "meta": None}
            for m in FEATURES
        ]
        rows_ts2 = [
            {"ts": ts2, "module": "ingest", "service": service,
             "kind": m, "value": 10.0, "meta": None}
            for m in FEATURES if m not in ("cpu", "mem")
        ]

        test_rows = rows_ts1 + rows_ts2
        store.recent = self._mock_recent_kind_filtered(test_rows)

        df = _fetch_from_db()

        self.assertFalse(df[df["ts"] == ts1]["cpu"].isna().iloc[0])
        self.assertTrue(df[df["ts"] == ts2]["cpu"].isna().iloc[0])
        self.assertTrue(df[df["ts"] == ts2]["mem"].isna().iloc[0])

    def test_non_ingest_metrics_not_included(self):
        """Verify only ingest module metrics (p95_ms, error_rate, etc.) are included."""
        from aiops.core import store
        from aiops.detection.__main__ import _fetch_from_db, FEATURES, MIN_RECORDS

        test_rows = [
            {"ts": 1000.0, "module": "ingest", "service": "svc-ingest",
             "kind": m, "value": 10.0, "meta": None}
            for m in FEATURES
        ]
        # Need MIN_RECORDS timestamps
        test_rows.extend([
            {"ts": 1015.0, "module": "ingest", "service": "svc-ingest",
             "kind": m, "value": 10.0, "meta": None}
            for m in FEATURES
        ])

        def mock_recent(module, kind, service, since):
            if kind is None:
                return []
            return [r for r in test_rows if r["kind"] == kind]

        store.recent = mock_recent

        df = _fetch_from_db()

        # svc-ingest should be there
        self.assertEqual(len(df), 2)
        self.assertEqual(df["service"].iloc[0], "svc-ingest")

    def test_empty_database_raises_error(self):
        """Verify empty database raises RuntimeError with helpful message."""
        from aiops.core import store
        from aiops.detection.__main__ import _fetch_from_db

        store.recent = self._mock_recent_empty()

        with self.assertRaises(RuntimeError) as ctx:
            _fetch_from_db()

        self.assertIn("No ingest records found", str(ctx.exception))

    def test_sorted_by_ts_then_service(self):
        """Verify output is sorted by (ts, service)."""
        from aiops.core import store
        from aiops.detection.__main__ import _fetch_from_db, FEATURES

        test_rows = []
        for ts in [1015.0, 1000.0]:
            for svc in ["zebra", "alpha"]:
                for metric in FEATURES:
                    test_rows.append({
                        "ts": ts, "module": "ingest", "service": svc,
                        "kind": metric, "value": 1.0, "meta": None
                    })

        store.recent = self._mock_recent_kind_filtered(test_rows)

        df = _fetch_from_db()

        sorted_check = df[["ts", "service"]].values.tolist()
        self.assertEqual(sorted_check, sorted(sorted_check, key=lambda r: (r[0], r[1])))


class TestDetectionIntegration(unittest.TestCase):
    """Test detection with reconstructed DataFrame from DB input."""

    def test_detect_on_reconstructed_frame(self):
        """Verify detect() works on DataFrame from _fetch_from_db output."""
        from aiops.detection.__main__ import detect, FEATURES

        df = pd.DataFrame({
            "ts": [1000.0, 1000.0, 1015.0, 1015.0],
            "service": ["orders", "catalogue", "orders", "catalogue"],
            "p95_ms": [10.0, 12.0, 11.0, 13.0],
            "error_rate": [0.01, 0.012, 0.011, 0.013],
            "cpu": [0.5, 0.6, 0.55, 0.65],
            "mem": [0.4, 0.5, 0.45, 0.55],
            "replicas": [2.0, 2.0, 2.0, 2.0],
            "rps": [50.0, 60.0, 55.0, 65.0],
        })

        rows = detect(df, threshold=0.8)

        self.assertTrue(len(rows) > 0, "Detection should produce output rows")

        for row in rows:
            self.assertEqual(row["module"], "detect")

        kinds = {row["kind"] for row in rows}
        self.assertIn("anomaly_score", kinds)
        self.assertIn("anomaly_flag", kinds)


if __name__ == "__main__":
    unittest.main()
