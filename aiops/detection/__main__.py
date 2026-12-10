"""Entry point: ``python -m aiops.detection``.

Detects anomalies from Contract-C metrics using Isolation Forest.

Live DB input:
    python -m aiops.detection --from-db

Output contracts:
    Each input (ts, service) row produces 2 output rows:
    - anomaly_score: float in [0, 1] (higher = more anomalous)
    - anomaly_flag: 1.0 if score >= threshold, else 0.0
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

from ..ingestion import sample_frame
from ..core import store


# Contract-C feature columns (from ingestion/__init__.py specification)
FEATURES = [
    "p95_ms",
    "error_rate",
    "cpu",
    "mem",
    "replicas",
    "rps",
]

# Default historical window for detection (minutes)
DEFAULT_WINDOW_MIN = int(os.environ.get("DETECT_WINDOW_MIN", "15"))
# Minimum records required for isolation forest
MIN_RECORDS = 2


def detect(frame, threshold=0.8):
    """Run a per-service Isolation Forest and return inference rows."""

    rows = []

    for service, group in frame.groupby("service"):
        work = group.copy()

        # Keep the original frame unchanged.
        # IsolationForest cannot consume missing numeric values.
        values = work[FEATURES].astype(float)
        values = values.fillna(values.median()).fillna(0.0)

        model = IsolationForest(
            random_state=42,
            contamination="auto",
        )
        model.fit(values)

        raw = model.score_samples(values)

        # Convert Isolation Forest's lower-is-more-anomalous score
        # into a normalized anomaly score in [0, 1].
        low = float(raw.min())
        high = float(raw.max())

        if high == low:
            scores = np.zeros(len(raw), dtype=float)
        else:
            scores = (high - raw) / (high - low)

        scores = np.clip(scores, 0.0, 1.0)

        for (_, row), score in zip(work.iterrows(), scores):
            score = float(score)
            flag = 1.0 if score >= threshold else 0.0

            meta = {
                "detector": "iforest",
                "threshold": threshold,
                "features": FEATURES,
            }

            rows.append(
                {
                    "ts": float(row["ts"]),
                    "module": "detect",
                    "service": service,
                    "kind": "anomaly_score",
                    "value": score,
                    "meta": meta,
                }
            )

            rows.append(
                {
                    "ts": float(row["ts"]),
                    "module": "detect",
                    "service": service,
                    "kind": "anomaly_flag",
                    "value": flag,
                    "meta": meta,
                }
            )

    return rows


def _selftest():
    frame = sample_frame()

    rows = detect(frame, threshold=0.8)

    assert rows, "detector returned no rows"

    scores = [
        row["value"]
        for row in rows
        if row["kind"] == "anomaly_score"
    ]
    flags = [
        row["value"]
        for row in rows
        if row["kind"] == "anomaly_flag"
    ]

    assert scores, "no anomaly_score rows"
    assert flags, "no anomaly_flag rows"

    assert all(0.0 <= value <= 1.0 for value in scores)
    assert all(value in (0.0, 1.0) for value in flags)

    # Verify the severity gate.
    for score, flag in zip(scores, flags):
        assert flag == (1.0 if score >= 0.8 else 0.0)

    # Verify rows satisfy the shared store contract.
    store.normalize(rows)

    # Inject an obvious outlier and verify that it is flagged.
    outlier = frame.iloc[0].copy()
    outlier["ts"] = float(outlier["ts"]) + 100.0
    outlier["p95_ms"] = 100000.0
    outlier["error_rate"] = 1.0
    outlier["cpu"] = 100.0
    outlier["mem"] = 100.0
    outlier["rps"] = 100000.0

    test_frame = pd.concat(
        [frame, pd.DataFrame([outlier])],
        ignore_index=True,
    )

    test_rows = detect(test_frame, threshold=0.8)

    outlier_flags = [
        row["value"]
        for row in test_rows
        if row["kind"] == "anomaly_flag"
        and row["ts"] == float(outlier["ts"])
    ]

    assert outlier_flags == [1.0], "injected outlier was not flagged"

    print("detect selftest OK")


def _fetch_from_db(module: str = "ingest", window_min: int = DEFAULT_WINDOW_MIN) -> pd.DataFrame:
    """Fetch Contract-C metrics from TimescaleDB inference table.

    Reads rows with module='ingest' and pivots the six metric kinds into columns.
    Each (ts, service) pair becomes one row with six metric columns.

    Args:
        module: Source module filter (default 'ingest' for ingestion metrics)
        window_min: Historical window in minutes to fetch

    Returns:
        DataFrame with columns [ts, service, p95_ms, error_rate, cpu, mem, replicas, rps]
        sorted by (ts, service). Empty DataFrame if no data or insufficient records.

    Raises:
        RuntimeError: If database connection fails or no data available
    """
    import psycopg2

    since = datetime.now(timezone.utc) - timedelta(minutes=window_min)

    # Fetch rows for specific metric kinds only (the six Contract-C metrics)
    rows = []
    for metric in FEATURES:
        rows.extend(store.recent(module=module, kind=metric, service=None, since=since.timestamp()))

    if not rows:
        raise RuntimeError(
            f"No {module} records found in the last {window_min} minutes. "
            f"Ensure the ingestion pipeline is running and persisting data."
        )

    # Group by (ts, service) and pivot kind into columns
    records = []

    # Collect values by (ts, service, kind)
    by_key = {}
    for row in rows:
        key = (row["ts"], row["service"])
        if key not in by_key:
            by_key[key] = {}
        by_key[key][row["kind"]] = row["value"]

    # Build records with all six metrics
    for (ts, service), metrics in by_key.items():
        record = {
            "ts": ts,
            "service": service,
        }
        for metric in FEATURES:
            record[metric] = metrics.get(metric)  # Missing metrics become None/NaN
        records.append(record)

    if not records:
        raise RuntimeError(
            f"No valid (ts, service, metric) combinations found. "
            f"Ensure ingestion data includes all required metrics."
        )

    df = pd.DataFrame(records)

    # Ensure column order matches Contract-C
    df = df[FEATURES + ["ts", "service"]]

    # Sort by (ts, service)
    df = df.sort_values(["ts", "service"]).reset_index(drop=True)

    # Check minimum records
    if len(df) < MIN_RECORDS:
        raise RuntimeError(
            f"Insufficient data: only {len(df)} records available, "
            f"minimum {MIN_RECORDS} required for detection."
        )

    return df


def _selftest_db_input():
    """Test DB input module with mocked store.recent()."""
    # Mock store.recent to provide test data
    original_recent = store.recent

    test_rows = []
    for ts in [1000.0, 1015.0, 1030.0, 1045.0]:
        for service in ["orders", "catalogue"]:
            for i, metric in enumerate(FEATURES):
                test_rows.append({
                    "ts": ts,
                    "module": "ingest",
                    "service": service,
                    "kind": metric,
                    "value": 10.0 * (i + 1) + ts / 1000,
                    "meta": None,
                })

    def mock_recent(module, kind, service, since):
        # Return rows filtered by the kind parameter
        if kind is None:
            return []  # This shouldn't happen in normal use
        return [r for r in test_rows if r["kind"] == kind]

    store.recent = mock_recent

    try:
        df = _fetch_from_db()

        assert len(df) == 8, f"expected 8 rows (2 services x 4 timestamps), got {len(df)}"
        assert list(df.columns) == FEATURES + ["ts", "service"], f"wrong columns: {list(df.columns)}"
        assert set(df["service"]) == {"orders", "catalogue"}, f"wrong services: {set(df['service'])}"
        assert df["p95_ms"].notna().all(), "expected all metrics present"
        # Check sorting: should be sorted by ts, then service
        sorted_check = df[["ts", "service"]].values.tolist()
        assert sorted_check == sorted(sorted_check, key=lambda r: (r[0], r[1])), "not sorted by (ts, service)"

        print("DB input reconstruction: ✓")
        print(f"  {len(df)} rows from {len(test_rows) // 6 // 2} (ts, service) pairs")

    finally:
        store.recent = original_recent


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        _selftest()
        return 0

    if "--selftest-db" in argv:
        _selftest_db_input()
        return 0

    if "--from-db" in argv:
        if "--write-example" in argv:
            print("--write-example cannot be combined with --from-db", file=sys.stderr)
            return 2
        # Live DB input path
        window_min = DEFAULT_WINDOW_MIN
        if "--window" in argv:
            idx = argv.index("--window")
            try:
                window_min = int(argv[idx + 1])
            except (IndexError, ValueError):
                print("--window requires a positive integer number of minutes",
                      file=sys.stderr)
                return 2
            if window_min <= 0:
                print("--window requires a positive integer number of minutes",
                      file=sys.stderr)
                return 2

        try:
            frame = _fetch_from_db(module="ingest", window_min=window_min)
            threshold = float(os.environ.get("ANOMALY_THRESHOLD", "0.8"))
            rows = detect(frame, threshold=threshold)
            store.write_idempotent(rows)
        except Exception as e:
            print(f"Detection database run failed: {type(e).__name__}: {e}",
                  file=sys.stderr)
            return 1

        print(f"detected from DB: {len(rows)} inference rows (window={window_min}min)")
        return 0

    # Default is an offline example. Persisting it requires explicit opt-in.
    threshold = float(os.environ.get("ANOMALY_THRESHOLD", "0.8"))
    rows = detect(sample_frame(), threshold=threshold)
    if "--write-example" in argv:
        store.write(rows)
        print(f"detection example: wrote {len(rows)} inference rows by explicit request")
    else:
        print(
            f"detection example: produced {len(rows)} inference rows; "
            "no database write (pass --write-example to persist)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
