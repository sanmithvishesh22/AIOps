from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from aiops.core import store
from aiops.forecasting import from_db
from aiops.prediction.__main__ import main
from aiops.prediction.inference import write_inference
from aiops.prediction.model import BreachPredictor


def _row(ts, service, kind, value):
    return {"ts": ts, "module": "ingest", "service": service,
            "kind": kind, "value": value, "meta": None}


def test_db_frame_preserves_service_timestamp_pairs_and_missing_values():
    frame = from_db.build_frame({
        "p95_ms": [_row(1015, "front-end", "p95_ms", 12),
                   _row(1000, "catalogue", "p95_ms", float("inf"))],
        "rps": [_row(1000, "front-end", "rps", 4)],
    })

    assert list(zip(frame.ts, frame.service)) == [
        (1000.0, "catalogue"), (1000.0, "front-end"), (1015.0, "front-end")
    ]
    assert np.isnan(frame.loc[0, "p95_ms"])
    assert frame.loc[1, "rps"] == 4
    assert np.isnan(frame.loc[2, "rps"])


def test_db_frame_rejects_invalid_values_and_duplicate_observations():
    with pytest.raises(ValueError, match="invalid value"):
        from_db.build_frame({"rps": [_row(1000, "front-end", "rps", "bad")]})
    row = _row(1000, "front-end", "rps", 1)
    with pytest.raises(ValueError, match="duplicate ingestion observation"):
        from_db.build_frame({"rps": [row, dict(row)]})


@pytest.mark.parametrize("from_db_mode", [False, True])
def test_cli_selects_db_only_when_requested_and_keeps_prometheus_default(
    monkeypatch, from_db_mode
):
    frame = pd.DataFrame({"ts": [1000.0], "service": ["front-end"], "p95_ms": [10.0]})
    calls = []
    import aiops.ingestion as ingestion
    import aiops.prediction.pipeline as pipeline

    monkeypatch.setattr(ingestion, "fetch", lambda: calls.append("prom") or frame)
    monkeypatch.setattr(from_db, "fetch_frame", lambda window: calls.append(("db", window)) or frame)
    monkeypatch.setattr(pipeline, "run_pipeline", lambda selected, **kw: (
        calls.append(("run", selected)) or SimpleNamespace(metrics={
            "pr_auc": 0.5, "holdout_precision": 0.5, "holdout_recall": 0.5,
            "threshold": 0.4, "threshold_target_met": True,
            "train_rows": 2, "test_rows": 1, "provisional": True,
        })
    ))
    monkeypatch.setattr(pipeline, "fit_production_predictor", lambda *a, **kw: object())

    main(["--from-db"] if from_db_mode else [])

    assert (calls[0][0] if from_db_mode else calls[0]) == (
        "db" if from_db_mode else "prom"
    )
    assert any(call[0] == "run" and call[1] is frame for call in calls)


def test_writer_uses_idempotent_helper_and_replays_exact_rows(monkeypatch):
    class Predictor:
        horizon_s = 120
        threshold = 0.4

        def predict(self, frame):
            return frame.assign(breach_prob=0.6, breach_duration_est=30.0)

    frame = pd.DataFrame({"ts": [1000.0, 1000.0],
                          "service": ["front-end", "catalogue"]})
    calls = []
    returns = iter((4, 0))

    def write_idempotent(rows):
        calls.append(list(rows))
        return next(returns)

    monkeypatch.setattr(store, "write_idempotent", write_idempotent)
    assert write_inference(Predictor(), frame) == 4
    assert write_inference(Predictor(), frame) == 0
    assert calls[0] == calls[1]
    assert len(calls[0]) == 4
    assert {row["module"] for row in calls[0]} == {"predict"}
    assert {row["kind"] for row in calls[0]} == {
        "breach_prob", "breach_duration_est"
    }
    assert all(row["meta"] == {"horizon_s": 120, "threshold": 0.4}
               for row in calls[0])


@pytest.mark.parametrize("probability,duration", [
    (float("nan"), 10.0), (float("inf"), 10.0), (0.5, float("nan")),
])
def test_prediction_rejects_nonfinite_model_outputs(probability, duration):
    class Classifier:
        def predict_proba(self, X):
            return np.tile([1.0 - probability, probability], (len(X), 1))

    class Regressor:
        def predict(self, X):
            return np.full(len(X), duration)

    predictor = BreachPredictor()
    predictor.classifier = Classifier()
    predictor.regressor = Regressor()
    predictor.threshold = 0.4
    frame = pd.DataFrame({column: [1.0] for column in predictor.feature_cols})

    with pytest.raises(ValueError, match="non-finite probability or duration"):
        predictor.predict(frame)
