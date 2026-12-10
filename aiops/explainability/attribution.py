from __future__ import annotations

import sys
import json

import numpy as np

from ..core import store


FEATURES = [
    "p95_ms",
    "error_rate",
    "cpu",
    "mem",
    "replicas",
    "rps",
]


def explain_score(feature_values, baseline_values):
    """
    Estimate feature contributions to an anomaly score.

    This is a heuristic feature-deviation attribution, not SHAP, causal proof,
    or model-derived feature importance. Raw deviations have mixed units, so a
    numerically large feature can dominate the normalized weights.
    """
    contributions = {}

    for feature in FEATURES:
        value = float(feature_values.get(feature, 0.0))
        baseline = float(baseline_values.get(feature, 0.0))
        contributions[feature] = abs(value - baseline)

    return contributions


def build_attribution(
    service,
    feature_values,
    baseline_values,
    incident_id="inc-1",
    ts=1000.0,
):
    contributions = explain_score(
        feature_values,
        baseline_values,
    )

    total = sum(contributions.values())

    if total == 0.0:
        normalized = {
            feature: 0.0
            for feature in FEATURES
        }
    else:
        normalized = {
            feature: value / total
            for feature, value in contributions.items()
        }

    return {
        "ts": float(ts),
        "module": "explain",
        "service": service,
        "kind": "attribution",
        "value": float(max(normalized.values())),
        "meta": {
            "incident_id": incident_id,
            "method": "feature_deviation",
            "attributions": normalized,
        },
    }


def _selftest():
    baseline = {
        "p95_ms": 100.0,
        "error_rate": 0.01,
        "cpu": 50.0,
        "mem": 50.0,
        "replicas": 3.0,
        "rps": 100.0,
    }

    anomalous = dict(baseline)
    anomalous["p95_ms"] = 500.0

    row = build_attribution(
        service="orders",
        feature_values=anomalous,
        baseline_values=baseline,
        incident_id="inc-selftest",
    )

    assert row["kind"] == "attribution"
    assert row["module"] == "explain"
    assert row["service"] == "orders"
    assert row["meta"]["incident_id"] == "inc-selftest"
    assert row["meta"]["attributions"]["p95_ms"] > 0.0
    assert np.isclose(
        sum(row["meta"]["attributions"].values()),
        1.0,
    )

    store.normalize([row])

    print("attribution selftest OK")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        _selftest()
        return 0

    row = build_attribution(
        service="orders",
        feature_values={
            "p95_ms": 500.0,
            "error_rate": 0.01,
            "cpu": 50.0,
            "mem": 50.0,
            "replicas": 3.0,
            "rps": 100.0,
        },
        baseline_values={
            "p95_ms": 100.0,
            "error_rate": 0.01,
            "cpu": 50.0,
            "mem": 50.0,
            "replicas": 3.0,
            "rps": 100.0,
        },
    )

    if "--write-example" in argv:
        store.write([row])
        print("explainability example: wrote attribution row by explicit request")
    else:
        print("explainability example (no database write):")
        print(json.dumps(row, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
