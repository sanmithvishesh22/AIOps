from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from aiops.core import store
from aiops.forecasting import config
from aiops.forecasting import from_db
from aiops.forecasting.__main__ import main
from aiops.forecasting.inference import inference_rows, write_forecast


def _row(ts, service, kind, value=1.0):
    return {"ts": ts, "module": "ingest", "service": service,
            "kind": kind, "value": value, "meta": None}


def test_build_frame_uses_exact_timestamp_service_keys_sorts_and_keeps_gaps():
    rows = {
        "p95_ms": [_row(1030, "orders", "p95_ms", 3),
                   _row(1000, "orders", "p95_ms", 1),
                   _row(1015, "catalogue", "p95_ms", 2)],
        "cpu": [_row(1000, "catalogue", "cpu", 4),
                _row(1000.0001, "orders", "cpu", 5)],
    }
    frame = from_db.build_frame(rows)

    assert list(frame.columns) == [
        "ts", "service", "p95_ms", "error_rate", "cpu", "mem", "replicas", "rps"
    ]
    assert list(zip(frame.ts, frame.service)) == [
        (1000.0, "catalogue"), (1000.0, "orders"),
        (1000.0001, "orders"), (1015.0, "catalogue"), (1030.0, "orders"),
    ]
    # Same service at a near-but-different timestamp remains a separate row.
    assert np.isnan(frame.loc[(frame.ts == 1000.0) & (frame.service == "orders"), "cpu"].iloc[0])
    assert frame.loc[(frame.ts == 1000.0001) & (frame.service == "orders"), "p95_ms"].isna().all()
    assert np.isnan(frame.loc[(frame.ts == 1000.0) & (frame.service == "orders"), "mem"].iloc[0])


def test_build_frame_rejects_duplicate_kind_observation():
    duplicate = _row(1000, "orders", "p95_ms")
    with pytest.raises(ValueError, match="duplicate ingestion observation"):
        from_db.build_frame({"p95_ms": [duplicate, dict(duplicate)]})


def test_fetch_frame_queries_each_ingestion_kind_with_same_window_boundary():
    seen = []

    def recent(module, kind, service=None, since=0.0):
        seen.append((module, kind, since))
        return []

    with patch.object(store, "recent", side_effect=recent):
        frame = from_db.fetch_frame(window_min=5, now=2000)

    assert frame.empty
    assert [kind for _, kind, _ in seen] == list(from_db.KINDS)
    assert all(module == "ingest" and since == 1700 for module, _, since in seen)


def test_latest_contiguous_frame_keeps_latest_15_second_segment_without_filling_gaps():
    frame = pd.DataFrame({
        "ts": [1000, 1015, 1030, 1060, 1075],
        "service": ["orders"] * 5,
        "p95_ms": [1.0, 2.0, 3.0, 6.0, 7.0],
    })
    selected, report = from_db.latest_contiguous_frame(frame, "p95_ms")

    assert selected.ts.tolist() == [1060.0, 1075.0]
    assert selected.p95_ms.tolist() == [6.0, 7.0]
    assert report["orders"]["irregular_intervals"] == 1
    assert report["orders"]["discarded_finite_rows"] == 3
    assert report["orders"]["status"] == "short_history"


def test_latest_contiguous_frame_does_not_bridge_missing_metric_values():
    frame = pd.DataFrame({
        "ts": [1000, 1015, 1030, 1045],
        "service": ["orders"] * 4,
        "p95_ms": [1.0, np.nan, 3.0, 4.0],
    })
    selected, report = from_db.latest_contiguous_frame(frame, "p95_ms")

    assert selected.ts.tolist() == [1030.0, 1045.0]
    assert report["orders"]["missing_target_rows"] == 1
    assert report["orders"]["discarded_finite_rows"] == 1


def test_latest_contiguous_frame_rejects_irregular_spacing_when_no_longer_run():
    frame = pd.DataFrame({"ts": [1000, 1020], "service": ["orders"] * 2,
                          "p95_ms": [1.0, 2.0]})
    selected, report = from_db.latest_contiguous_frame(frame, "p95_ms")
    assert selected.ts.tolist() == [1020.0]
    assert report["orders"]["irregular_intervals"] == 1


def _fake_run():
    return SimpleNamespace(metrics=lambda: {
        "services": {}, "metric": "mae", "horizon_s": 120,
        "cadence_s": 15, "season_s": 600, "n_compared": 0,
    }, comparisons={})


def test_cli_uses_database_only_with_from_db_and_keeps_default_prometheus(monkeypatch):
    frame = pd.DataFrame({"ts": [1000.0], "service": ["orders"], "p95_ms": [2.0]})
    monkeypatch.setattr("aiops.forecasting.pipeline.run_forecast", lambda *a, **k: _fake_run())
    monkeypatch.setattr("aiops.forecasting.pipeline.assert_main_beats_baselines", lambda _: None)

    with patch("aiops.ingestion.fetch", return_value=frame) as prom_fetch, \
         patch("aiops.forecasting.from_db.fetch_frame", return_value=frame) as db_fetch, \
         patch("aiops.forecasting.from_db.latest_contiguous_frame", return_value=(frame, {})):
        assert main([]) == 0
        prom_fetch.assert_called_once()
        db_fetch.assert_not_called()

        prom_fetch.reset_mock()
        assert main(["--from-db"]) == 0
        db_fetch.assert_called_once()
        prom_fetch.assert_not_called()


def test_cli_rejects_non_p95_persistence_before_fetch():
    with patch("aiops.ingestion.fetch") as prom_fetch:
        with pytest.raises(SystemExit) as exc:
            main(["--column", "rps", "--write"])
    assert exc.value.code == 2
    prom_fetch.assert_not_called()


def test_non_p95_forecast_run_cannot_be_persisted():
    with pytest.raises(ValueError, match="only for p95_ms"):
        write_forecast(SimpleNamespace(forecast_column="rps"))


@pytest.fixture
def p95_run():
    from aiops.forecasting.pipeline import run_forecast

    count = config.SEASON_M + config.MIN_TAIL_STEPS
    frame = pd.DataFrame({
        "ts": [1000 + 15 * i for i in range(count)],
        "service": ["orders"] * count,
        "p95_ms": np.arange(count, dtype=float),
    })
    return run_forecast(frame)


def test_forecast_writer_uses_idempotent_store_and_preserves_contract(p95_run):
    rows = inference_rows(p95_run)
    with patch.object(store, "write_idempotent", return_value=len(rows)) as idempotent, \
         patch.object(store, "write") as plain_insert:
        assert write_forecast(p95_run) == len(rows)

    idempotent.assert_called_once_with(rows)
    plain_insert.assert_not_called()
    assert {row["kind"] for row in rows} == {
        "forecast_p95", "forecast_p95_snaive", "forecast_p95_tree"
    }
    assert all(row["module"] == "forecast" for row in rows)
    assert all(row["service"] == "orders" for row in rows)
    for row in rows:
        meta = row["meta"]
        assert meta["horizon_s"] == p95_run.horizon_s
        assert meta["cadence_s"] == p95_run.cadence_s
        assert meta["season_s"] == p95_run.season_s
        assert meta["step"] in range(1, 9)
        assert meta["instrument_quality"] is True
        assert meta["provisional"] is True
        assert isinstance(meta["model"], str)


def test_empty_forecast_output_does_not_call_store(p95_run):
    empty_run = SimpleNamespace(forecast_column="p95_ms", per_service={})
    with patch.object(store, "write_idempotent") as idempotent, \
         patch.object(store, "write") as plain_insert:
        assert write_forecast(empty_run) == 0
    idempotent.assert_not_called()
    plain_insert.assert_not_called()


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_forecast_writer_rejects_nonfinite_output_before_opening_store(p95_run, bad_value):
    p95_run.per_service["orders"].main.values[0] = bad_value

    with patch.object(store, "write_idempotent") as idempotent:
        with pytest.raises(ValueError, match="finite timestamps and values"):
            write_forecast(p95_run)

    idempotent.assert_not_called()


def test_p95_output_metadata_contract_is_unchanged(p95_run):
    rows = inference_rows(p95_run)
    assert rows
    assert all({"horizon_s", "model", "cadence_s", "season_s", "step",
                "instrument_quality", "provisional"} <= set(row["meta"])
               for row in rows)
    assert all("forecast_column" not in row["meta"] for row in rows)
