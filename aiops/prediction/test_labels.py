import numpy as np
import pandas as pd
import pytest

from aiops.prediction.labels import label_frame
from aiops.prediction.pipeline import prepare_dataset


def _frame():
    return pd.DataFrame({
        "ts": np.arange(12, dtype=float) * 15,
        "service": "svc",
        "p95_ms": 100.0,
        "error_rate": 0.001,
        "cpu": 0.5,
        "mem": 1024.0,
        "replicas": 2.0,
        "rps": 10.0,
    })


def test_missing_forward_metric_cannot_become_a_negative_training_label():
    frame = _frame()
    frame.loc[4, "p95_ms"] = np.nan
    labeled = label_frame(frame, horizon_s=120)

    assert not labeled.loc[0, "y_major"]
    assert not labeled.loc[0, "label_valid"]


def test_missing_cadence_sample_invalidates_forward_label_window():
    frame = _frame().drop(index=4).reset_index(drop=True)
    labeled = label_frame(frame, horizon_s=120)

    assert not labeled.loc[0, "label_valid"]


def test_infinite_future_metric_does_not_produce_valid_negative():
    frame = _frame()
    frame.loc[4, "error_rate"] = np.inf
    labeled = label_frame(frame, horizon_s=120)

    assert not labeled.loc[0, "y_major"]
    assert not labeled.loc[0, "label_valid"]


def test_no_complete_windows_reports_metric_gaps_instead_of_only_history_length():
    frame = _frame().iloc[:3].copy()
    frame.loc[1, "p95_ms"] = np.nan

    with pytest.raises(ValueError, match="complete finite p95/error-rate observations"):
        prepare_dataset(frame, horizon_s=30)
