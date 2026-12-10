from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from aiops.core import store
from aiops.forecasting import from_db
from aiops.scaling import __main__ as cli
from aiops.scaling.controller import ScalerController
from aiops.scaling.k8s import MockScaleClient
from aiops.scaling.policy import CapacityAnchor, desired_replicas


def _row(ts, service, kind, value):
    return {"ts": ts, "module": "ingest", "service": service,
            "kind": kind, "value": value, "meta": None}


def test_db_frame_keeps_exact_rows_services_and_missing_rps():
    frame = from_db.build_frame({
        "rps": [_row(1030, "front-end", "rps", 3),
                _row(1000, "catalogue", "rps", 1),
                _row(1015, "front-end", "rps", float("inf"))],
    })

    assert list(zip(frame.ts, frame.service)) == [
        (1000.0, "catalogue"), (1015.0, "front-end"), (1030.0, "front-end")
    ]
    assert np.isnan(frame.loc[1, "rps"])
    assert frame.loc[2, "rps"] == 3


def test_db_scaler_history_does_not_bridge_gaps_or_invent_rps():
    frame = pd.DataFrame({
        "ts": [1000, 1015, 1030, 1045, 1060],
        "service": ["front-end"] * 5,
        "rps": [10.0, 11.0, np.nan, 20.0, 21.0],
    })
    selected, diagnostics = from_db.latest_contiguous_frame(frame, "rps")

    assert selected.ts.tolist() == [1045.0, 1060.0]
    assert selected.rps.tolist() == [20.0, 21.0]
    assert diagnostics["front-end"]["status"] == "short_history"
    assert diagnostics["front-end"]["missing_target_rows"] == 1


class _FakeController:
    calls = []

    def __init__(self, client, **kwargs):
        self.client = client
        self.kwargs = kwargs
        self.run_args = None
        self.outcomes = []
        self.errors = []

    def run(self, frame, **kwargs):
        self.run_args = (frame, kwargs)
        self.outcomes = [SimpleNamespace(
            service="front-end", current=2, target=4, reason="dry-run"
        )]
        self.__class__.calls.append(self)
        return SimpleNamespace(outcomes=self.outcomes, errors=[])

    def write_rows(self, run):
        return 1


@pytest.mark.parametrize("args, expected_source, apply, write", [
    ([], "prom", False, False),
    (["--write"], "prom", False, True),
    (["--from-db", "--services", "front-end"], "db", False, False),
    (["--apply"], "prom", True, False),
])
def test_cli_source_selection_and_apply_write_are_independent(
    monkeypatch, capsys, args, expected_source, apply, write
):
    raw_db = pd.DataFrame({
        "ts": np.arange(60, dtype=float) * 15 + 1000,
        "service": ["front-end"] * 60,
        "rps": np.full(60, 100.0),
    })
    prom_calls, db_calls, readonly_calls, mutating_calls = [], [], [], []
    import aiops.ingestion as ingestion
    import aiops.scaling.controller as controller_module
    import aiops.scaling.k8s as k8s_module

    monkeypatch.setattr(ingestion, "fetch", lambda: prom_calls.append(True) or raw_db)
    monkeypatch.setattr(from_db, "fetch_frame", lambda window: (
        db_calls.append(window) or raw_db
    ))
    monkeypatch.setattr(controller_module, "ScalerController", _FakeController)

    def readonly():
        readonly_calls.append(True)
        return object()

    def mutating():
        mutating_calls.append(True)
        return object()

    monkeypatch.setattr(k8s_module, "K8sReadOnlyScaleClient", readonly)
    monkeypatch.setattr(k8s_module, "K8sScaleClient", mutating)
    _FakeController.calls.clear()

    assert cli.main(args) == 0

    assert bool(prom_calls) is (expected_source == "prom")
    assert bool(db_calls) is (expected_source == "db")
    assert bool(readonly_calls) is (not apply)
    assert bool(mutating_calls) is apply
    controller = _FakeController.calls[-1]
    assert controller.run_args[1]["apply"] is apply
    assert bool(capsys.readouterr().out.find("wrote 1") >= 0) is write


class _RecordingForecaster:
    def __init__(self):
        self.seen = []

    def forecast(self, series):
        self.seen.append(np.asarray(series, dtype=float).copy())
        return SimpleNamespace(values=np.array([200.0, 220.0]))


def test_controller_dry_run_and_explicit_apply_use_sorted_rps_for_selected_service():
    frame = pd.DataFrame({
        "ts": [1030.0, 1000.0, 1015.0, 1000.0],
        "service": ["front-end", "front-end", "front-end", "catalogue"],
        "rps": [30.0, 10.0, 20.0, 999.0],
    })
    forecaster = _RecordingForecaster()
    dry_client = MockScaleClient(current={"front-end": 2})
    controller = ScalerController(
        dry_client, anchor_rps=42.0, services=("front-end",),
        forecaster=forecaster,
    )

    dry_run = controller.run(frame, now_ts=1030.0)
    assert dry_run.outcomes[0].target == 8
    assert dry_run.rows[0]["ts"] == 1030.0
    assert not dry_client.calls
    assert forecaster.seen[0].tolist() == [10.0, 20.0, 30.0]

    apply_client = MockScaleClient(current={"front-end": 2})
    apply_run = ScalerController(
        apply_client, anchor_rps=42.0, services=("front-end",),
        forecaster=_RecordingForecaster(),
    ).run(frame, now_ts=1030.0, apply=True)
    assert apply_run.applied == ["front-end"]
    assert len(apply_client.calls) == 1


def test_replica_policy_bounds_are_preserved():
    anchor = CapacityAnchor(42.0, "unit-test")
    assert desired_replicas(1.0, anchor, last_known_good=2).replicas == 2
    assert desired_replicas(100000.0, anchor, last_known_good=2).replicas == 10


def test_scaler_writer_is_idempotent_and_replays_same_rows(monkeypatch):
    frame = pd.DataFrame({"ts": [1000.0], "service": ["front-end"], "rps": [100.0]})
    controller = ScalerController(
        MockScaleClient(current={"front-end": 2}), anchor_rps=42.0,
        forecaster=_RecordingForecaster(),
    )
    run = controller.run(frame, now_ts=1000.0)
    captured = []
    returns = iter((1, 0))

    def write_idempotent(rows):
        captured.append(list(rows))
        return next(returns)

    monkeypatch.setattr(store, "write_idempotent", write_idempotent)
    assert controller.write_rows(run) == 1
    assert controller.write_rows(run) == 0
    assert captured[0] == captured[1]
    assert captured[0][0]["module"] == "scaler"
    assert captured[0][0]["kind"] == "replicas_target"
