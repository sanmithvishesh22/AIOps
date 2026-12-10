"""Offline checks for the ingestion CLI and its persistence pipeline."""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import runpy
import sys
import unittest
from unittest.mock import Mock, patch

import pandas as pd


class TestIngestionCLI(unittest.TestCase):
    def setUp(self):
        self.frame = pd.DataFrame({
            "ts": [1000.0, 1015.0],
            "service": ["orders", "orders"],
            "p95_ms": [10.0, 11.0],
            "error_rate": [0.01, float("nan")],
            "cpu": [0.5, 0.55],
            "mem": [0.4, 0.45],
            "replicas": [2.0, 2.0],
            "rps": [50.0, 55.0],
        })

    def test_json_flag_is_recognized_before_fetch_and_stdout_is_json_only(self):
        from aiops.ingestion import __main__ as cli

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(cli, "fetch", return_value=self.frame) as fetch:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                status = cli.main(["--json"])

        fetch.assert_called_once_with()
        self.assertEqual(status, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(stdout.getvalue().count("\n"), 1)
        records = json.loads(stdout.getvalue(), parse_constant=self.fail)
        self.assertEqual(len(records), 2)
        self.assertIsNone(records[1]["error_rate"])

    def test_fetch_diagnostics_stay_on_stderr(self):
        from aiops.ingestion import __main__ as cli

        stdout, stderr = io.StringIO(), io.StringIO()

        def fetch():
            print("diagnostic", file=sys.stderr)
            return self.frame.iloc[:1]

        with patch.object(cli, "fetch", side_effect=fetch):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                self.assertEqual(cli.main(["--json"]), 0)
        self.assertTrue(stdout.getvalue().startswith("[{"))
        self.assertEqual(stderr.getvalue(), "diagnostic\n")

    def test_python_m_executes_package_main_with_argv(self):
        stdout = io.StringIO()
        sys.modules.pop("aiops.ingestion.__main__", None)
        with patch("aiops.ingestion.fetch", return_value=self.frame.iloc[:1]):
            with patch.object(sys, "argv", ["aiops.ingestion", "--json"]):
                with contextlib.redirect_stdout(stdout):
                    with self.assertRaisesRegex(SystemExit, "0"):
                        runpy.run_module("aiops.ingestion", run_name="__main__")
        self.assertEqual(len(json.loads(stdout.getvalue())), 1)

    def test_watcher_module_is_importable(self):
        module = importlib.import_module("aiops.ingest_watcher")
        self.assertIsNotNone(module)
        self.assertIsNotNone(importlib.import_module("aiops.ingest_watcher.__main__"))


class TestPipelineExitStatus(unittest.TestCase):
    def run_pipeline(self, ingestion_status, watcher_status):
        from aiops.ingestion import pipeline

        ingestion = Mock(stdout=Mock(), wait=Mock(return_value=ingestion_status))
        watcher = Mock(wait=Mock(return_value=watcher_status))
        with patch.object(pipeline.subprocess, "Popen", side_effect=[ingestion, watcher]) as popen:
            status = pipeline.main()

        self.assertEqual(popen.call_args_list[0].args[0][-2:], ["aiops.ingestion", "--json"])
        self.assertEqual(popen.call_args_list[1].args[0][-1], "aiops.ingest_watcher")
        self.assertIs(popen.call_args_list[1].kwargs["stdin"], ingestion.stdout)
        ingestion.stdout.close.assert_called_once()
        return status

    def test_ingestion_failure_is_nonzero(self):
        self.assertEqual(self.run_pipeline(1, 0), 1)

    def test_watcher_failure_is_nonzero(self):
        self.assertEqual(self.run_pipeline(0, 1), 1)

    def test_no_data_watcher_status_is_propagated(self):
        self.assertEqual(self.run_pipeline(0, 2), 2)

    def test_ingestion_failure_takes_precedence(self):
        self.assertEqual(self.run_pipeline(2, 1), 2)


if __name__ == "__main__":
    unittest.main()
