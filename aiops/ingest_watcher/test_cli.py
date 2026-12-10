"""Focused watcher input and idempotent-writer tests; no live database."""
from __future__ import annotations

import contextlib
import io
import json
import math
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from . import mapper
from . import __main__ as watcher


class WatcherInputTests(unittest.TestCase):
    def run_input(self, raw: bytes):
        stdout, stderr = io.StringIO(), io.StringIO()
        stdin = SimpleNamespace(buffer=io.BytesIO(raw))
        with patch.object(watcher.sys, "stdin", stdin), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = watcher.main([])
        return status, stdout.getvalue(), stderr.getvalue()

    def test_invalid_json_fails_instead_of_becoming_empty_success(self):
        status, stdout, stderr = self.run_input(b"not-json")
        self.assertEqual(status, 1)
        self.assertEqual(stdout, "")
        self.assertIn("Invalid JSON", stderr)

    def test_empty_json_batch_is_reported_as_no_ingestion(self):
        status, stdout, stderr = self.run_input(b"[]")
        self.assertEqual(status, 2)
        self.assertEqual(stdout, "")
        self.assertIn("No Prometheus records received", stderr)

    def test_empty_pipe_fails(self):
        status, stdout, stderr = self.run_input(b"")
        self.assertEqual(status, 1)
        self.assertEqual(stdout, "")
        self.assertIn("No JSON input", stderr)

    def test_all_missing_metrics_fail_but_are_not_written_as_zero(self):
        record = {"ts": 1000.0, "service": "orders"}
        status, stdout, stderr = self.run_input(json.dumps([record]).encode())
        self.assertEqual(status, 2)
        self.assertEqual(stdout, "")
        self.assertIn("6 missing/invalid/nonfinite values skipped", stderr)

    def test_invalid_json_metric_types_are_omitted(self):
        record = {"ts": 1000.0, "service": "orders", "rps": "0", "cpu": True}
        with patch.object(watcher, "write_batch") as write:
            status, stdout, stderr = self.run_input(json.dumps([record]).encode())
        self.assertEqual(status, 2)
        self.assertEqual(stdout, "")
        self.assertIn("6 missing/invalid/nonfinite values skipped", stderr)
        write.assert_not_called()

    def test_partial_metrics_persist_and_report_missing_count(self):
        record = {"ts": 1000.0, "service": "orders", "rps": 0.0, "cpu": None}
        with patch.object(watcher, "write_batch", return_value=(1, 0)) as write:
            status, stdout, stderr = self.run_input(json.dumps([record]).encode())
        self.assertEqual(status, 0)
        self.assertEqual(stderr, "")
        self.assertIn("Persisted: 1 rows, 0 duplicates skipped, 5 missing/invalid/nonfinite metrics skipped", stdout)
        self.assertEqual(len(write.call_args.args[0]), 1)
        self.assertEqual(write.call_args.args[0][0]["kind"], "rps")
        self.assertEqual(write.call_args.args[0][0]["value"], 0.0)

    def test_replay_reports_duplicates_without_negative_missing_count(self):
        record = {
            "ts": 1000.0, "service": "orders", "p95_ms": 1.0,
            "error_rate": 0.0, "cpu": 0.0, "mem": 0.0,
            "replicas": 0.0, "rps": 0.0,
        }
        with patch.object(watcher, "write_batch", return_value=(0, 6)):
            status, stdout, stderr = self.run_input(json.dumps([record]).encode())
        self.assertEqual(status, 0)
        self.assertEqual(stderr, "")
        self.assertIn("Persisted: 0 rows, 6 duplicates skipped, 0 missing/invalid/nonfinite metrics skipped", stdout)

    def test_database_error_fails_watcher(self):
        record = {"ts": 1000.0, "service": "orders", "rps": 1.0}
        with patch.object(watcher, "write_batch", side_effect=RuntimeError("unavailable")):
            status, stdout, stderr = self.run_input(json.dumps([record]).encode())
        self.assertEqual(status, 1)
        self.assertEqual(stdout, "")
        self.assertIn("Database error: unavailable", stderr)

    def test_nonfinite_timestamp_and_empty_service_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "finite Unix timestamp"):
            mapper.IngestionRecord.from_dict({"ts": math.inf, "service": "orders"})
        with self.assertRaisesRegex(ValueError, "non-empty string"):
            mapper.IngestionRecord.from_dict({"ts": 1000.0, "service": " "})


class IdempotentWriterTests(unittest.TestCase):
    def test_duplicate_rows_use_contract_key_and_report_conflict_skip(self):
        class Cursor:
            def __init__(self, conn):
                self.conn = conn
                self.rowcount = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                self.conn.statements.append((sql, params))
                if sql.startswith("INSERT INTO inference"):
                    self.rowcount = next(self.conn.insert_counts)

            def fetchone(self):
                return (1,)

        class Connection:
            def __init__(self):
                self.insert_counts = iter((1, 0))
                self.statements = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def cursor(self):
                return Cursor(self)

        conn = Connection()
        rows = [
            {"ts": 1000.0, "module": "ingest", "service": "orders",
             "kind": "rps", "value": 0.0},
            {"ts": 1000.0, "module": "ingest", "service": "orders",
             "kind": "rps", "value": 0.0},
        ]
        with patch.object(watcher.store, "_connect", return_value=conn):
            self.assertEqual(watcher.write_batch(rows), (1, 1))

        insert_sql = [sql for sql, _ in conn.statements if sql.startswith("INSERT INTO")]
        self.assertEqual(len(insert_sql), 2)
        self.assertTrue(all(
            "ON CONFLICT (ts, module, service, kind) DO NOTHING" in sql
            for sql in insert_sql
        ))
        self.assertTrue(all(params[0] == 1000.0 and params[2:4] == ("orders", "rps")
                            for _, params in conn.statements if params is not None))


if __name__ == "__main__":
    unittest.main()
